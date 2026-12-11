const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");
const vm = require("node:vm");

const repo = path.join(__dirname, "../..");
const source = fs.readFileSync(path.join(repo, "raw/home-assistant/front-door-tablet.js"), "utf8");
const config = require("../../raw/home-assistant/front-door-dashboard.json").views[0].cards[0];
const { eventRows, collectionRows, taskRows, SurfaceAddTask } = vm.runInNewContext(
  source + "\n({ eventRows, collectionRows, taskRows, SurfaceAddTask })",
  {
    document: { createElement: () => ({}) },
    HTMLElement: class {},
    customElements: { define() {} },
  },
);

test("the agenda uses the HA day at the DST change and excludes cancelled and expired dates", () => {
  const rows = eventRows(
    [
      {
        summary: "After midnight",
        start: { dateTime: "2026-10-24T22:15:00Z" },
        end: { dateTime: "2026-10-24T23:00:00Z" },
      },
      { summary: "All day", start: { date: "2026-10-25" }, end: { date: "2026-10-26" } },
      { summary: "Still in progress", start: { date: "2026-10-23" }, end: { date: "2026-10-26" } },
      { summary: "Expired", start: { date: "2026-10-24" }, end: { date: "2026-10-25" } },
      { summary: "Next week", start: { date: "2026-11-01" }, end: { date: "2026-11-02" } },
      { summary: "Cancelled", start: { date: "2026-10-25" }, status: "CANCELLED" },
    ],
    "2026-10-25",
    "Europe/Amsterdam",
  );
  assert.deepEqual(
    Array.from(rows, (event) => [event.name, event.day]),
    [
      ["Still in progress", "2026-10-23"],
      ["All day", "2026-10-25"],
      ["After midnight", "2026-10-25"],
    ],
  );
});

test("bins keep today's tied pickups first and ignore invalid and past dates", () => {
  const states = Object.fromEntries(
    config.bins.map(({ entity }, index) => [
      entity,
      {
        state: "active",
        attributes: { Sort_date: ["20260329", "20260329", "20260328", "20260230"][index] },
      },
    ]),
  );
  const rows = collectionRows(
    config.bins,
    states,
    new Date("2026-03-28T23:05:00Z"),
    "Europe/Amsterdam",
  );
  assert.deepEqual(
    Array.from(rows, ({ name, days }) => [name, days]),
    [
      ["GFT", 0],
      ["Paper", 0],
      ["PMD", null],
      ["Residual", null],
    ],
  );
});

test("save distinguishes date-only and explicit midnight and retains failed input", async () => {
  const form = new SurfaceAddTask();
  const button = {},
    output = {};
  const elements = {
    title: { value: " Bins " },
    date: { value: "2026-12-11" },
    time: { value: "" },
  };
  let resets = 0;
  form.form = {
    elements,
    querySelector: (key) => (key === "button" ? button : output),
    reset: () => resets++,
  };
  let data;
  form.hass = {
    callService: async (domain, service, fields) => {
      assert.equal(domain + "." + service, "todo.add_item");
      data = fields;
    },
  };
  await form.save();
  assert.equal(data.item, "Bins");
  assert.equal(data.due_date, "2026-12-11");
  assert.equal(data.due_datetime, undefined);
  assert.equal(output.textContent, "Task saved.");
  elements.date.value = "2026-12-12";
  elements.time.value = "00:00";
  await form.save();
  assert.equal(data.due_datetime, "2026-12-12T00:00:00");
  assert.equal(data.due_date, undefined);
  form.hass.callService = async () => {
    throw Error();
  };
  await form.save();
  assert.equal(resets, 2);
  assert.equal(output.textContent, "Could not save the task.");
  assert.equal(button.disabled, false);
});

test("the read-only Tasks tile sits between Calendar and Bins and orders open tasks", () => {
  const tile = source.split('id="calendar"')[1].split('id="bins"')[0];
  assert.match(tile, /id="tasks"/);
  assert.doesNotMatch(tile, /<(input|button|form)\b/);
  const zone = "Europe/Amsterdam";
  const time = new Intl.DateTimeFormat("en-GB", {
    timeZone: zone,
    hour: "2-digit",
    minute: "2-digit",
  });
  const date = new Intl.DateTimeFormat("en-GB", {
    timeZone: "UTC",
    day: "numeric",
    month: "short",
  });
  const items = [
    ["Undated", null],
    ["Later", "2026-12-13"],
    ["Today", "2026-12-11"],
    ["Early", "2026-12-11T08:00:00Z"],
    ["Now", "2026-12-11T09:00:00Z"],
  ].map(([summary, due]) => ({ summary, due, status: "needs_action" }));
  items.push({ summary: "Finished", status: "completed" });
  const rows = taskRows(items, new Date("2026-12-11T09:00:01Z"), zone, time, date);
  assert.deepEqual(
    Array.from(rows, (r) => [r.name, r.label]),
    [
      ["Early", "Overdue · Today · 09:00"],
      ["Now", "Today · 10:00"],
      ["Today", "Today"],
      ["Later", "13 Dec"],
      ["Undated", "No date"],
    ],
  );
});
