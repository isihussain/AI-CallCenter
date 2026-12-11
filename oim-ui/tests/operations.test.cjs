const test = require("node:test");
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const { environment, flush, UI } = require("./helpers.cjs");

const html = fs.readFileSync(path.join(UI, "index.html"), "utf8");

test("operations panels load tenant-scoped readiness, monitoring, usage, callbacks, and retention", async () => {
  const requests = [];
  let analyticsEmpty = false;
  let pendingAnalytics = null;
  let liveAlerts = [];
  const notifications = [];
  const env = environment(html, "en", async (url, options = {}) => {
    const pathName = new URL(url, "http://localhost").pathname;
    requests.push({ url: String(url), pathName, options });
    const values = {
      "/api/me": { user: { id: 2, name: "Demo tenant", role: "customer" } },
      "/api/readiness": {
        tenant_id: 2,
        tenant_name: "Demo tenant",
        diagnostics: {
          sip: { configured: true, registration: "unverified" },
          realtime: { configured: true, connection: "unverified" },
          webhook: { configured: false, last_received_at: null },
        },
        checks: [
          { key: "sip", ready: true },
          { key: "provider", ready: true },
          { key: "greeting", ready: false },
          { key: "knowledge", ready: false },
        ],
      },
      "/api/tenant/ai-settings": { greeting: "Hello there", voice: "alloy" },
      "/api/usage-report": {
        filters: { date_from: "2026-10-01", date_to: "2026-10-30" },
        daily: [
          {
            day: "2026-10-29",
            calls: 2,
            billed_credits: 1.5,
            estimated_openai_usd: null,
            metered_calls: 0,
            total_tokens: 0,
          },
        ],
        tenants: [],
      },
      "/api/callbacks": {
        items: [
          {
            id: 8,
            phone: "+1 555 111 2222",
            reason: "Billing help",
            status: "pending",
            created_at: 1793232000,
          },
        ],
      },
      "/api/analytics/summary": {
        tenant_id: 2,
        filters: { date_from: "2026-10-01", date_to: "2026-10-30", timezone: "UTC" },
        kpis: {
          total_calls: 10,
          completed_calls: 9,
          failed_calls: 1,
          active_calls: 0,
          incoming_calls: 0,
          rejected_calls: 0,
          total_duration_seconds: 540,
          average_duration_seconds: 60.0,
          max_duration_seconds: 120,
          billed_credits: 5.5,
          estimated_openai_usd: 0.052,
          total_tokens: 3500,
          input_tokens: 2000,
          output_tokens: 1500,
          input_audio_tokens: 0,
          output_audio_tokens: 0,
          success_rate_percent: 90.0,
        },
        by_status: { ended: 9, failed: 1, active: 0, incoming: 0, rejected_no_credit: 0 },
        by_outcome: { resolved: 8, unresolved: 1 },
        conversion: { appointments_count: 2, callbacks_count: 1 },
      },
      "/api/privacy": {
        transcript_retention_days: 45,
        last_purged_at: null,
      },
      "/api/live-calls": {
        active: [{ call_id: "active-call-1", started_at: 1793232000 }],
        failures: [],
        alerts: liveAlerts,
      },
    };
    if (pathName === "/api/analytics/summary" && pendingAnalytics) {
      const resolve = pendingAnalytics;
      pendingAnalytics = null;
      return new Promise((finish) => resolve(() => finish({ok:true,json:async()=>values[pathName]})));
    }
    if (pathName === "/api/analytics/summary" && analyticsEmpty)
      values[pathName] = { filters: {}, kpis: { total_calls: 0, success_rate_percent: null, average_duration_seconds: null, estimated_openai_usd: null, metered_calls: 0 }, by_status: {}, by_outcome: {}, conversion: {} };
    return { ok: true, json: async () => values[pathName] || { ok: true } };
  });
  env.context.setInterval = () => 0;
  env.window.Notification = function Notification(title, options) { notifications.push({title, options}); };
  env.window.Notification.permission = "granted";
  env.window.Notification.requestPermission = async () => "granted";
  env.context.location = env.window.location;
  env.context.Option = function Option(label, value) {
    const option = env.document.createElement("option");
    option.textContent = label;
    option.value = value;
    return option;
  };
  env.run("operations.js");
  await flush();
  await flush();
  assert.match(env.document.querySelector("#call-diagnostics").textContent, /signing secret is missing/);
  assert.match(env.document.querySelector("#call-diagnostics").textContent, /registration has not been verified/);

  assert.equal(env.document.querySelector("#setup-tenant-name").textContent, "Demo tenant");
  assert.match(env.document.querySelector("#readiness-count").textContent, /2\/4/);
  assert.equal(env.document.querySelectorAll("#readiness-checks a").length, 4);
  assert.equal(env.document.querySelector("#greeting-preview").textContent, "Hello there");
  assert.match(env.document.querySelector("#active-call-list").textContent, /active-call-1/);
  assert.match(env.document.querySelector("#usage-status").textContent, /recorded usage only/i);
  assert.match(env.document.querySelector("#usage-daily-body").textContent, /No usage data/);
  assert.match(env.document.querySelector("#callbacks-body").textContent, /\+1 555 111 2222/);
  assert.equal(env.document.querySelector("#retention-days").value, "45");
  assert.equal(env.document.querySelector("#analytics-total-calls").textContent, "10");
  assert.equal(env.document.querySelector("#analytics-success-rate").textContent, "90%");
  assert.equal(env.document.querySelector("#analytics-avg-duration").textContent, "60s");
  assert.equal(env.document.querySelector("#analytics-conversions").textContent, "3");
  let releaseOldAnalytics;
  pendingAnalytics = (release) => { releaseOldAnalytics = release; };
  env.document.querySelector("#analytics-refresh").click();
  await flush();
  analyticsEmpty = true;
  env.document.querySelector("#analytics-refresh").click();
  await flush();
  assert.equal(env.document.querySelector("#analytics-success-rate").textContent, "—");
  assert.equal(env.document.querySelector("#analytics-avg-duration").textContent, "—");
  assert.equal(env.document.querySelector("#analytics-openai-usd").textContent, "—");
  releaseOldAnalytics();
  await flush();
  assert.equal(env.document.querySelector("#analytics-success-rate").textContent, "—");
  env.document.querySelector("#enable-alert-notifications").click();
  await flush();
  assert.match(env.document.querySelector("#alert-notification-status").textContent, /Notifications enabled/);
  liveAlerts = [{code: "recent_call_failures", count: 3}];
  env.document.querySelector("#live-refresh").click();
  await flush();
  assert.equal(notifications.length, 1);
  assert.match(env.document.querySelector("#operations-alerts").textContent, /3 calls failed/);
  env.document.querySelector("#live-refresh").click();
  await flush();
  assert.equal(notifications.length, 1);
  assert.ok(requests.some((entry) => entry.pathName === "/api/readiness"));
  assert.ok(requests.some((entry) => entry.pathName === "/api/callbacks"));
  assert.ok(requests.some((entry) => entry.pathName === "/api/analytics/summary"));
  assert.ok(requests.every((entry) => !entry.url.includes("tenant_id=3")));
});

test("late callback responses cannot replace the selected customer's list", async () => {
  let resolveOld;
  const oldResponse = new Promise((resolve) => { resolveOld = resolve; });
  const env = environment(html, "en", async (url) => {
    const parsed = new URL(url, "http://localhost");
    let value = {};
    if (parsed.pathname === "/api/me") value = { user: { id: 1, name: "Admin", role: "admin" } };
    else if (parsed.pathname === "/api/admin/tenants") value = { items: [{id:2,name:"First"},{id:3,name:"Second"}] };
    else if (parsed.pathname === "/api/callbacks") {
      if (parsed.searchParams.get("tenant_id") === "2") return oldResponse;
      value = {items:[{id:3,phone:"SECOND-CALLBACK",reason:"",status:"pending",created_at:1}]};
    } else if (parsed.pathname === "/api/readiness") value = {checks:[]};
    else if (parsed.pathname === "/api/tenant/ai-settings") value = {};
    else if (parsed.pathname === "/api/live-calls") value = {active:[],failures:[],alerts:[]};
    else if (parsed.pathname === "/api/usage-report") value = {filters:{},daily:[],tenants:[]};
    else if (parsed.pathname === "/api/analytics/summary") value = {filters:{},kpis:{},by_status:{},by_outcome:{},conversion:{}};
    else if (parsed.pathname === "/api/privacy") value = {};
    return {ok:true,json:async()=>value};
  });
  env.context.setInterval = () => 0;
  env.context.location = env.window.location;
  env.context.Option = function Option(label, value) { const option = env.document.createElement("option"); option.textContent=label; option.value=value; return option; };
  for (const id of ["usage-tenant", "analytics-tenant"]) {
    const select = env.document.getElementById(id);
    select.add = (option) => select.append(option);
  }
  const selector = env.document.querySelector("#dashboard-tenant");
  for (const id of [2,3]) { const option=env.document.createElement("option"); option.value=String(id); option.textContent=String(id); selector.append(option); }
  selector.value="2";
  env.run("operations.js");
  await flush(); await flush();
  selector.value="3";
  selector.dispatchEvent(new env.window.Event("change"));
  await flush(); await flush();
  resolveOld({ok:true,json:async()=>({items:[{id:2,phone:"FIRST-CALLBACK",status:"pending",created_at:1}]})});
  await flush(); await flush();
  assert.match(env.document.querySelector("#callbacks-body").textContent,/SECOND-CALLBACK/);
  assert.doesNotMatch(env.document.querySelector("#callbacks-body").textContent,/FIRST-CALLBACK/);
});
