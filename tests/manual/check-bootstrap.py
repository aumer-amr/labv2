#!/usr/bin/env python3
"""Exercise bootstrap recipes with local fixtures."""

import os
from pathlib import Path
import shutil
import stat
import subprocess
import tempfile


ROOT = Path(__file__).resolve().parents[2]
FLUX_RELEASE = Path("kubernetes/apps/flux-system/flux-instance/app/helmrelease.yaml")
COMMAND_FIXTURE = """#!/usr/bin/env bash
set -euo pipefail
case "${0##*/}" in
    gum)
        [[ "$6" != fatal ]] || { printf '%s\n' "$7" >&2; exit 1; }
        ;;
    helm)
        [[ "$*" == "show crds oci://example.test/stack --version 1.2.3" ]]
        for name in alpha beta; do
            echo "---"
            echo "kind: CustomResourceDefinition"
            echo "metadata: {name: ${name}.monitoring.coreos.com}"
            echo "spec: {group: monitoring.coreos.com}"
        done
        ;;
    helmfile)
        echo "kind: CustomResourceDefinition"
        echo "metadata: {name: other.example.test}"
        ;;
    kubectl)
        if [[ "$1 $2" == 'get crd' ]]; then
            [[ "$*" == "get crd $3 --ignore-not-found --output=name" ]]
            [[ -z "${FAIL_CRD_GET:-}" ]] || exit 42
            if [[ -f "$FIXTURE_DIR/$3" ]]; then echo "crd/$3"; fi
            exit 0
        elif [[ "$*" == 'create --filename -' ]]; then
            name=$(jq -er '.metadata.name')
            (set -o noclobber; echo created > "$FIXTURE_DIR/$name")
            exit 0
        elif [[ "$*" == 'apply --server-side --force-conflicts --filename -' ]]; then
            [[ "$(yq '.metadata.name')" == other.example.test ]]
            exit
        fi
        if [[ "$1" == get ]]; then
            [[ "$2" == nodes && "$3" == --output=name && "$4" == --request-timeout=* ]]
            calls=$(wc -l < "$FIXTURE_DIR/node-queries")
            printf 'get nodes\n' >> "$FIXTURE_DIR/node-queries"
            if [[ "$NODE_FIXTURE" == mixed ]] && (( calls > 0 )); then
                # A Ready node and a NotReady node are both registered.
                printf 'node/ready\nnode/not-ready\n'
            fi
        else
            [[ "$*" == "--namespace flux-system apply --server-side --filename -" ]]
            cat >/dev/null
        fi
        ;;
    sops)
        [[ "$1" == decrypt ]]
        printf '%s\n' "${2##*/}" >> "$FIXTURE_DIR/decryptions"
        cat "$2"
        ;;
    topf)
        printf '%s\n' "$*" >> "$FIXTURE_DIR/topf-calls"
        case "$*" in
            'secrets --confirm=false'|'apply --auto-bootstrap --confirm=false') exit 0 ;;
            talosconfig|'kubeconfig --validity 8760h') ;;
            *) exit 99 ;;
        esac
        printf 'generated %s\n' "$1"
        exit "$TOPF_EXIT_CODE"
        ;;
esac
"""


def main():
    with tempfile.TemporaryDirectory() as temp:
        fixture = Path(temp)
        for path in (
            Path("justfile"),
            Path("bootstrap/mod.just"),
            Path("scripts/write-admin-config.py"),
        ):
            (fixture / path).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / path, fixture / path)

        bin_dir = fixture / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "command-fixture"
        stub.write_text(COMMAND_FIXTURE)
        stub.chmod(0o755)
        for command in ("gum", "kubectl", "sops", "topf", "helm", "helmfile"):
            (bin_dir / command).symlink_to(stub.name)

        clock = fixture / "clock"
        clock.write_text('sleep() { SECONDS=$((SECONDS + $1)); }\n')

        env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "BASH_ENV": str(clock),
            "XDG_RUNTIME_DIR": str(fixture),
            "FIXTURE_DIR": str(fixture),
        }

        def run(recipe, **variables):
            return subprocess.run(
                ["just", "bootstrap", recipe],
                cwd=fixture,
                env={**env, **variables},
                capture_output=True,
                text=True,
                timeout=15,
            )

        (fixture / "talos").mkdir()
        for name, directory in (("talosconfig", fixture / "talos"), ("kubeconfig", fixture)):
            config = directory / name
            config.write_text("previous configuration\n")
            config.chmod(0o644)

            result = run(f"talos-{name}", TOPF_EXIT_CODE="42")
            assert result.returncode == 42, result.stderr
            assert config.read_text() == "previous configuration\n"
            assert not list(directory.glob(f".{name}.*"))

            result = run(f"talos-{name}", TOPF_EXIT_CODE="0")
            assert result.returncode == 0, result.stderr
            assert config.read_text() == f"generated {name}\n"
            assert stat.S_IMODE(config.stat().st_mode) == 0o600
            assert not list(directory.glob(f".{name}.*"))

        # Simulate a mount that cannot enforce mode 0600 for kubeconfig.
        (fixture / "sitecustomize.py").write_text(
            "from itertools import count\n"
            "import os\n"
            "fchmod = os.fchmod\n"
            "calls = count()\n"
            "os.fchmod = lambda fd, mode: fchmod(fd, 0o644 if next(calls) == 1 else mode)\n"
        )
        topf_calls = fixture / "topf-calls"
        topf_calls.write_text("")
        result = run("talos", PYTHONPATH=str(fixture), TOPF_EXIT_CODE="0")
        assert result.returncode != 0, result.stderr
        assert "Cannot set mode 0600" in result.stderr
        assert str(fixture / "kubeconfig") in result.stderr
        assert topf_calls.read_text() == ""
        assert not list((fixture / "talos").glob(".talosconfig.*"))
        assert not list(fixture.glob(".kubeconfig.*"))

        result = run("talos", TOPF_EXIT_CODE="0")
        assert result.returncode == 0, result.stderr
        assert topf_calls.read_text().splitlines() == [
            "secrets --confirm=false",
            "apply --auto-bootstrap --confirm=false",
            "talosconfig",
            "kubeconfig --validity 8760h",
        ]

        source = fixture / "kubernetes/apps/observability/kube-prometheus-stack/app/ocirepository.yaml"
        source.parent.mkdir(parents=True)
        source.write_text("spec: {url: oci://example.test/stack, ref: {tag: 1.2.3}}\n")
        alpha, beta = (fixture / f"{name}.monitoring.coreos.com" for name in ("alpha", "beta"))
        result = run("apps-crds", FAIL_CRD_GET="1")
        assert result.returncode != 0 and not alpha.exists() and not beta.exists(), result.stderr
        result = run("apps-crds")
        assert result.returncode == 0, result.stderr
        assert alpha.read_text() == beta.read_text() == "created\n"
        alpha.write_text("updated by Flux\n")
        beta.unlink()
        for _ in range(2):
            result = run("apps-crds")
            assert result.returncode == 0, result.stderr
            assert alpha.read_text() == "updated by Flux\n"
            assert beta.read_text() == "created\n"

        queries = fixture / "node-queries"
        queries.write_text("")
        result = run("apps-ready", NODE_FIXTURE="mixed")
        assert result.returncode == 0, result.stderr
        assert queries.read_text().splitlines() == ["get nodes", "get nodes"]

        queries.write_text("")
        result = run("apps-ready", NODE_FIXTURE="empty")
        assert result.returncode != 0, result.stderr
        assert "Timed out waiting for a node to register" in result.stderr
        assert len(queries.read_text().splitlines()) > 1

        release = fixture / FLUX_RELEASE
        release.parent.mkdir(parents=True)
        for path in (
            "bootstrap/sops-age.sops.yaml",
            "kubernetes/components/sops/cluster-secrets.sops.yaml",
        ):
            secret = fixture / path
            secret.parent.mkdir(parents=True, exist_ok=True)
            secret.write_text("fake fixture contents\n")

        decryptions = fixture / "decryptions"
        regular_secrets = ["sops-age.sops.yaml", "cluster-secrets.sops.yaml"]

        def run_secrets(url):
            release.write_text(f"spec: {{values: {{instance: {{sync: {{url: {url}}}}}}}}}\n")
            decryptions.write_text("")
            result = run("apps-secrets")
            return result, decryptions.read_text().splitlines()

        result, attempted = run_secrets("https://example.test/repo.git")
        assert result.returncode == 0, result.stderr
        assert attempted == regular_secrets, attempted

        ssh_url = "ssh://git@example.test/repo.git"
        result, attempted = run_secrets(ssh_url)
        assert result.returncode != 0, result.stderr
        assert "Failed to apply secret" in result.stderr
        assert attempted == ["deploy-key.sops.yaml"], attempted

        (fixture / "bootstrap/deploy-key.sops.yaml").write_text("fake fixture key\n")
        result, attempted = run_secrets(ssh_url)
        assert result.returncode == 0, result.stderr
        assert attempted == ["deploy-key.sops.yaml", *regular_secrets], attempted

    print("Bootstrap checks passed")


if __name__ == "__main__":
    main()
