"""Fixed status projection for the approved network/echo deployment."""

from datetime import datetime
import http.client
import json
import os
import re
import ssl
from pathlib import Path

TOKEN_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def status():
    connection = http.client.HTTPSConnection(os.environ["KUBERNETES_SERVICE_HOST"],
        int(os.environ["KUBERNETES_SERVICE_PORT_HTTPS"]), timeout=5,
        context=ssl.create_default_context(cafile=str(TOKEN_DIR / "ca.crt")))
    try:
        connection.request("GET", "/apis/apps/v1/namespaces/network/deployments/echo/status",
                           headers={"Authorization": "Bearer " + (TOKEN_DIR / "token").read_text().strip()})
        response = connection.getresponse()
        if response.status != 200:
            raise ValueError("Status unavailable")
        raw = response.read(1024 * 1024 + 1)
        if len(raw) > 1024 * 1024:
            raise ValueError("Status unavailable")
        return project(json.loads(raw))
    except (ValueError, KeyError, TypeError, OSError, http.client.HTTPException):
        raise RuntimeError("Echo status unavailable") from None
    finally:
        connection.close()


def project(obj):
    meta = obj["metadata"]
    if (obj["kind"], meta["namespace"], meta["name"]) != ("Deployment", "network", "echo"):
        raise ValueError("Unexpected workload")
    observed = obj.get("status", {})
    fields = {"generation": meta["generation"], "observedGeneration": observed.get("observedGeneration"),
              "desired": obj["spec"]["replicas"], "updated": observed.get("updatedReplicas", 0),
              "ready": observed.get("readyReplicas", 0), "available": observed.get("availableReplicas", 0)}
    if any(type(value) is not int or value < 0 for value in fields.values()):
        raise ValueError("Incomplete status")
    revision = meta.get("annotations", {}).get("deployment.kubernetes.io/revision", "")
    if re.fullmatch(r"[1-9][0-9]{0,15}", revision):
        fields["revision"] = int(revision)
    deadline = obj["spec"].get("progressDeadlineSeconds")
    if type(deadline) is int and deadline > 0:
        fields["progressDeadlineSeconds"] = deadline
        for cond in observed.get("conditions", []):
            if cond.get("type") != "Progressing" or fields["observedGeneration"] != fields["generation"]:
                continue
            if cond.get("reason") == "ProgressDeadlineExceeded" and cond.get("status") == "False":
                fields["progressDeadlineExceeded"] = True
            elif cond.get("status") == "True" and cond.get("lastUpdateTime"):
                updated = datetime.fromisoformat(cond["lastUpdateTime"].replace("Z", "+00:00"))
                if updated.tzinfo is not None:
                    fields["progressDeadlineAt"] = int(updated.timestamp()) + deadline
    return {"namespace": "network", "workload": "echo", **fields}


if __name__ == "__main__":
    from mcp.server.mcpserver import MCPServer
    from mcp.server.transport_security import TransportSecuritySettings
    from mcp.types import ToolAnnotations

    server = MCPServer("Echo rollout status", log_level="WARNING")
    server.tool(name="echo_status", annotations=ToolAnnotations(readOnlyHint=True, destructiveHint=False,
                                                               openWorldHint=False))(status)
    server.run(transport="streamable-http", host="0.0.0.0", port=8080, stateless_http=True, json_response=True,
               transport_security=TransportSecuritySettings(allowed_hosts=[
                   "echo-status:*", "echo-status.ai:*", "echo-status.ai.svc:*", "echo-status.ai.svc.cluster.local:*",
               ]))
