"""The dashboards' chat (app/hub_chat.py) with a fake Anthropic client: routing, hand-over, cost, cap, auth,
secrets, pruning. Run with:  pip install -r requirements.txt httpx pytest  &&  pytest tests"""
import json
import os
import tempfile
import time
from types import SimpleNamespace as NS

_tmp = tempfile.mkdtemp()
os.environ.setdefault("DB_PATH", os.path.join(_tmp, "votes.db"))
os.environ.setdefault("HUB_DB_PATH", os.path.join(_tmp, "hub.db"))
os.environ["HUB_TOKEN"] = "test-hub-token"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app.main import app  # noqa: E402
from app import hub, hub_chat  # noqa: E402

client = TestClient(app)
H = {"X-Hub-Token": "test-hub-token", "X-Hub-User": "Pawe%C5%82"}   # "Paweł", URL-encoded as the page sends it


# ---------------------------------------------------------------- a fake Anthropic client

def text(t):
    return NS(type="text", text=t)


def tool(name, args, i="t1"):
    return NS(type="tool_use", name=name, input=args, id=i)


def usage(i=1000, o=200, cr=0, cw=0, iterations=None):
    return NS(input_tokens=i, output_tokens=o, cache_read_input_tokens=cr, cache_creation_input_tokens=cw, iterations=iterations)


def resp(content, stop="end_turn", model=hub_chat.HAIKU, u=None):
    return NS(content=content, stop_reason=stop, model=model, usage=u or usage())


class Fake:
    def __init__(self, haiku=(), sonnet=()):
        self.script = {hub_chat.HAIKU: list(haiku), hub_chat.SONNET: list(sonnet)}
        self.calls = []
        self.messages = NS(create=self._create)
        self.beta = NS(messages=NS(create=self._create_beta))

    def with_options(self, **kw):
        return self

    def _create(self, **kw):
        self.calls.append(("plain", {**kw, "messages": list(kw["messages"])}))
        return self.script[kw["model"]].pop(0)

    def _create_beta(self, **kw):
        self.calls.append(("beta", {**kw, "messages": list(kw["messages"])}))
        return self.script[kw["model"]].pop(0)

    def models(self):
        return [kw["model"] for _, kw in self.calls]


@pytest.fixture(autouse=True)
def clean():
    with hub.hdb() as c:
        for t in ("rows", "metrics", "chat_threads", "chat_msgs", "chat_log", "chat_docs"):
            c.execute(f"DELETE FROM {t}")
        c.execute("DELETE FROM kv WHERE key NOT IN ('settings', 'lists')")
    os.environ.pop("CHAT_MONTHLY_CAP_USD", None)
    yield
    hub_chat._client_override = None


def use(fake):
    hub_chat._client_override = fake
    return fake


def add(tab, **data):
    r = client.post(f"/v1/hub/rows/{tab}", json={"data": data}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()["row"]


def ask(message, **kw):
    r = client.post("/v1/hub/chat", json={"message": message, **kw}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


# ---------------------------------------------------------------- auth

def test_needs_the_token():
    for method, path in [("post", "/v1/hub/chat"), ("get", "/v1/hub/chat/threads"), ("get", "/v1/hub/chat/threads/1"),
                         ("delete", "/v1/hub/chat/threads/1"), ("get", "/v1/hub/chat/usage"),
                         ("get", "/v1/hub/chat/knowledge"), ("put", "/v1/hub/chat/knowledge")]:
        kw = {"json": {"message": "hi", "docs": [{"name": "a", "text": "b"}]}} if method in ("post", "put") else {}
        assert getattr(client, method)(path, **kw).status_code == 403, path
        assert getattr(client, method)(path, headers={"X-Hub-Token": "nope"}, **kw).status_code == 403, path


# ---------------------------------------------------------------- routing

def test_route_first():
    assert hub_chat.route_first("How many contacts are in Replied?", "auto") == (hub_chat.HAIKU, "")
    assert hub_chat.route_first("Write a follow-up mail to Bob", "auto") == (hub_chat.SONNET, "writing")
    assert hub_chat.route_first("Zusammenfassung der Woche bitte", "auto") == (hub_chat.SONNET, "writing")
    assert hub_chat.route_first("Napisz maila do Kate", "auto") == (hub_chat.SONNET, "writing")
    assert hub_chat.route_first("What do the rules say about the hand limit?", "auto") == (hub_chat.SONNET, "rules question")
    assert hub_chat.route_first("Wie geht die Regel für Gebote?", "auto") == (hub_chat.SONNET, "rules question")
    assert hub_chat.route_first("what is our cash?", "sonnet") == (hub_chat.SONNET, "asked for Sonnet")


def test_haiku_answers_a_lookup_with_a_tool():
    add("products", SKU="GS-EN", Product="Generation Ship (EN)")
    add("sales", Date="2026-11-02", Channel="Convention", SKU="GS-EN", Units=3, **{"Gross EUR": 135, "Fees EUR": 5})
    fake = use(Fake(haiku=[
        resp([NS(type="thinking", thinking="", signature="sig"),
              tool("summarize_rows", {"table": "Sales", "search": "", "filters": [], "group_by": "Channel",
                                      "group_dates_by_month": False, "sum_columns": ["Net EUR", "Units"]})], stop="tool_use",
             u=usage(2000, 100, cw=1500)),
        resp([text("**130 €** net at conventions.\n\nSource: Sales table")], u=usage(300, 50, cr=3500)),
    ]))
    out = ask("How much did we sell at conventions?")
    assert out["model_used"] == "Haiku" and not out["escalated"]
    assert out["answer"].startswith("**130 €**")
    assert out["tools_used"] == ["summarize_rows"]
    # the tool ran on the real data and its result went back with the thinking block unchanged
    second = fake.calls[1][1]["messages"]
    assert second[-2]["content"][0].type == "thinking"
    result = json.loads(second[-1]["content"][0]["content"])
    assert result["groups"]["Convention"]["Net EUR"] == 130.0 and result["total"]["Units"] == 3
    # request shape: adaptive thinking, explicit effort, no forced tool, no fallbacks on Haiku, cached prefix
    kind, kw = fake.calls[0]
    assert kind == "plain" and "fallbacks" not in kw and "tool_choice" not in kw
    assert kw["thinking"] == {"type": "adaptive"} and kw["output_config"] == {"effort": "medium"}
    assert kw["system"][-1]["cache_control"] == {"type": "ephemeral"}
    assert [t["name"] for t in kw["tools"]][-1] == "pass_to_sonnet" and all(t["strict"] for t in kw["tools"])
    assert "today is" in kw["messages"][-1]["content"][0]["text"] and "Paweł" in kw["messages"][-1]["content"][0]["text"]
    # cost: (2000*0.10 + 100*0.50 + 1500*0.125 + 300*0.10 + 50*0.50 + 3500*0.01) / 1e6
    expect = (2000 * 0.10 + 100 * 0.50 + 1500 * 0.125 + 300 * 0.10 + 50 * 0.50 + 3500 * 0.01) / 1e6
    assert abs(out["cost_usd"] - round(expect, 5)) < 1e-9
    assert abs(out["month_cost_usd"] - round(expect, 4)) < 1e-6
    t = client.get(f"/v1/hub/chat/threads/{out['thread_id']}", headers=H).json()
    assert [m["role"] for m in t["messages"]] == ["user", "assistant"]
    assert t["messages"][1]["model_used"] == "Haiku"


def test_haiku_hands_over_to_sonnet():
    fake = use(Fake(
        haiku=[resp([tool("pass_to_sonnet", {"reason": "needs Sales and Money together"})], stop="tool_use", u=usage(1000, 40))],
        sonnet=[resp([tool("get_dashboard", {"section": "money"})], stop="tool_use", model=hub_chat.SONNET, u=usage(1000, 100)),
                resp([text("Runway is unknown: no cash balance yet.")], model=hub_chat.SONNET, u=usage(500, 80))]))
    out = ask("How long does the cash last at this month's sales?")
    assert out["escalated"] and out["model_used"] == "Sonnet"
    assert out["escalation_reason"] == "needs Sales and Money together"
    assert out["tools_used"] == ["pass_to_sonnet", "get_dashboard"]
    assert fake.models() == [hub_chat.HAIKU, hub_chat.SONNET, hub_chat.SONNET]
    kind, kw = fake.calls[1]
    assert kind == "beta" and kw["fallbacks"] == "default" and kw["betas"] == [hub_chat.FALLBACK_BETA]
    assert all(t["name"] != "pass_to_sonnet" for t in kw["tools"])
    assert kw["output_config"] == {"effort": hub_chat.EFFORT[hub_chat.SONNET]}
    # Sonnet starts from the text question only: none of Haiku's blocks
    assert len(kw["messages"]) == 1 and kw["messages"][0]["role"] == "user"
    haiku_cost = (1000 * 0.10 + 40 * 0.50) / 1e6
    sonnet_cost = (1000 * 2 + 100 * 10 + 500 * 2 + 80 * 10) / 1e6
    assert abs(out["cost_usd"] - round(haiku_cost + sonnet_cost, 5)) < 1e-9


def test_writing_goes_to_sonnet_and_ask_again_replaces_the_answer():
    fake = use(Fake(haiku=[resp([text("Bob is in stage Replied.")])]))
    first = ask("Which stage is Bob in?")
    assert first["model_used"] == "Haiku"
    fake = use(Fake(sonnet=[resp([text("Bob is in Replied since 3 Dec.")], model=hub_chat.SONNET)]))
    again = ask("Which stage is Bob in?", thread_id=first["thread_id"], model="sonnet")
    assert again["model_used"] == "Sonnet" and again["escalation_reason"] == "asked for Sonnet"
    assert fake.calls[0][1]["messages"][0]["role"] == "user" and len(fake.calls[0][1]["messages"]) == 1   # no Haiku answer
    t = client.get(f"/v1/hub/chat/threads/{first['thread_id']}", headers=H).json()
    assert [m["role"] for m in t["messages"]] == ["user", "assistant", "assistant"]
    # the next question carries the thread as text: the question once, Sonnet's (last) answer
    fake = use(Fake(sonnet=[resp([text("Dear Bob, ...")], model=hub_chat.SONNET)]))
    out = ask("Draft a short follow-up mail to him", thread_id=first["thread_id"])
    assert out["model_used"] == "Sonnet" and out["escalation_reason"] == "writing" and fake.models() == [hub_chat.SONNET]
    msgs = fake.calls[0][1]["messages"]
    assert [m["role"] for m in msgs] == ["user", "assistant", "user"]
    assert msgs[1]["content"] == "Bob is in Replied since 3 Dec."


def test_threads_are_per_person():
    use(Fake(haiku=[resp([text("ok")])]))
    out = ask("hello?")
    other = {**H, "X-Hub-User": "Kate"}
    assert client.get(f"/v1/hub/chat/threads/{out['thread_id']}", headers=other).status_code == 404
    assert client.post("/v1/hub/chat", json={"message": "x", "thread_id": out["thread_id"]}, headers=other).status_code == 404
    assert client.get("/v1/hub/chat/threads", headers=other).json()["threads"] == []
    assert [t["id"] for t in client.get("/v1/hub/chat/threads", headers=H).json()["threads"]] == [out["thread_id"]]
    assert client.delete(f"/v1/hub/chat/threads/{out['thread_id']}", headers=H).status_code == 200
    assert client.get("/v1/hub/chat/threads", headers=H).json()["threads"] == []


def test_refusals_and_cut_answers():
    use(Fake(haiku=[resp([], stop="refusal")], sonnet=[resp([text("Here is the answer.")], model=hub_chat.SONNET)]))
    out = ask("some question")
    assert out["escalated"] and out["escalation_reason"] == "Haiku declined to answer" and out["answer"] == "Here is the answer."
    use(Fake(sonnet=[resp([], stop="refusal", model=hub_chat.SONNET)]))
    out = ask("some question", model="sonnet")
    assert "can't help" in out["answer"]
    use(Fake(haiku=[resp([text("Partial")], stop="max_tokens")]))
    assert "cut short" in ask("another")["answer"]


def test_the_tool_loop_ends():
    loop = [resp([tool("list_tables", {}, i=f"t{i}")], stop="tool_use") for i in range(hub_chat.MAX_STEPS - 1)]
    fake = use(Fake(haiku=loop + [resp([text("Done looking.")])]))
    out = ask("what tables are there")
    assert out["answer"] == "Done looking." and len(fake.calls) == hub_chat.MAX_STEPS
    assert fake.calls[-1][1]["tool_choice"] == {"type": "none"}
    assert all("tool_choice" not in kw for _, kw in fake.calls[:-1])


# ---------------------------------------------------------------- cost, cap, usage

def test_usage_cost():
    c, tok = hub_chat.usage_cost(usage(100_000, 1_000_000), hub_chat.HAIKU)
    assert abs(c - (0.01 + 0.50)) < 1e-9 and tok["in"] == 100_000
    c, _ = hub_chat.usage_cost(usage(150_000, 1000), hub_chat.HAIKU)          # over 100K: the long rates
    assert abs(c - (150_000 * 0.50 + 1000 * 2.50) / 1e6) < 1e-12
    c, _ = hub_chat.usage_cost(usage(0, 0, cr=1_000_000, cw=1_000_000), hub_chat.SONNET)
    assert abs(c - (0.10 + 2.50)) < 1e-9
    its = [NS(type="message", model=hub_chat.SONNET, input_tokens=1000, output_tokens=0, cache_read_input_tokens=0,
              cache_creation_input_tokens=0),
           NS(type="fallback_message", model="claude-sonnet-5", input_tokens=1000, output_tokens=500,
              cache_read_input_tokens=1000, cache_creation_input_tokens=0)]
    c, tok = hub_chat.usage_cost(usage(1000, 500, iterations=its), hub_chat.SONNET)
    assert abs(c - (1000 * 2 + 1000 * 2 + 500 * 10 + 1000 * 0.20) / 1e6) < 1e-12 and tok["in"] == 2000


def test_monthly_cap_and_usage():
    with hub.hdb() as c:
        c.execute("INSERT INTO chat_log (at, month, user, models, escalated, cost, usage) VALUES (?, ?, 'x', ?, 1, 29.99, '{}')",
                  (int(time.time()), hub_chat._month(), f"{hub_chat.HAIKU},{hub_chat.SONNET}"))
    use(Fake(haiku=[resp([text("fine")])]))
    assert ask("one more?")["answer"] == "fine"
    u = client.get("/v1/hub/chat/usage", headers=H).json()
    assert u["questions"] == 2 and u["escalations"] == 1 and u["cap_usd"] == 30
    assert u["by_model"]["Sonnet"]["questions"] == 1 and u["by_model"]["Haiku"]["questions"] == 1
    os.environ["CHAT_MONTHLY_CAP_USD"] = "29.5"
    use(Fake())
    r = client.post("/v1/hub/chat", json={"message": "and another?"}, headers=H)
    assert r.status_code == 429 and "budget" in r.json()["detail"]
    os.environ["CHAT_MONTHLY_CAP_USD"] = "100"
    use(Fake(haiku=[resp([text("ok again")])]))
    assert ask("now?")["answer"] == "ok again"


def test_cost_stays_logged_when_a_thread_is_deleted_and_old_chats_are_pruned():
    use(Fake(haiku=[resp([text("a")], u=usage(10_000, 1000))]))
    out = ask("question")
    before = client.get("/v1/hub/chat/usage", headers=H).json()["cost_usd"]
    client.delete(f"/v1/hub/chat/threads/{out['thread_id']}", headers=H)
    assert client.get("/v1/hub/chat/usage", headers=H).json()["cost_usd"] == before > 0
    old = int(time.time()) - 91 * 86400
    with hub.hdb() as c:
        tid = c.execute("INSERT INTO chat_threads (user, title, created_at, updated_at) VALUES ('Paweł', 'old', ?, ?)", (old, old)).lastrowid
        c.execute("INSERT INTO chat_msgs (thread, role, text, at) VALUES (?, 'user', 'old', ?)", (tid, old))
        c.execute("INSERT INTO chat_log (at, month, user, models, escalated, cost, usage) VALUES (?, '2025-01', 'x', '', 0, 1, '{}')",
                  (int(time.time()) - 401 * 86400,))
        c.execute("INSERT INTO chat_log (at, month, user, models, escalated, cost, usage) VALUES (?, '2026-01', 'x', '', 0, 1, '{}')",
                  (int(time.time()) - 300 * 86400,))
    use(Fake(haiku=[resp([text("b")])]))
    ask("new question")
    with hub.hdb() as c:
        assert c.execute("SELECT COUNT(*) FROM chat_threads WHERE id = ?", (tid,)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM chat_msgs WHERE thread = ?", (tid,)).fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM chat_log WHERE month = '2025-01'").fetchone()[0] == 0
        assert c.execute("SELECT COUNT(*) FROM chat_log WHERE month = '2026-01'").fetchone()[0] == 1


def test_not_set_up_without_a_key(monkeypatch):
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    r = client.post("/v1/hub/chat", json={"message": "hi"}, headers=H)
    assert r.status_code == 503 and "ANTHROPIC_API_KEY" in r.json()["detail"]


# ---------------------------------------------------------------- tools: data, secrets, knowledge

SECRETS = ["cal-secret-123", "abc123mailboxhash", "gcal-refresh-xyz", "sk-ant-should-never-show", "test-hub-token",
           "customer@example.com", "+49 170 1234567", "Geheimweg 7"]


def test_tools_never_show_secrets(monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-should-never-show")
    with hub.hdb() as c:
        hub.kv_put(c, "calendar_secret", "cal-secret-123")
        hub.kv_put(c, "mailboxes", {"b1": {"id": "b1", "owner": "Kate", "email": "kate@hcg.com", "token_hash": "abc123mailboxhash",
                                          "last_report": int(time.time())}})
        hub.kv_put(c, "gcal_state", {"refresh": "gcal-refresh-xyz"})
        s = hub.kv_get(c, "settings", {})
        s["API token"] = "sk-ant-should-never-show"
        hub.kv_put(c, "settings", s)
    r = client.post("/v1/hub/import", headers=H, json={"tab": "orders", "rows": [
        {"Order": "HCG-1001", "Name": "Kim Customer", "Email": "customer@example.com", "Phone": "+49 170 1234567",
         "Address": "Geheimweg 7", "Status": "Paid", "Total": 45}]})   # store-written columns: only by import
    assert r.json()["imported"] == 1
    add("support", Name="Kim Customer", Email="customer@example.com", Address="Geheimweg 7", Kind="Missing part")
    calls = [("list_tables", {}), ("get_company_settings", {}), ("get_mail_sync", {"contact": ""}),
             ("get_metrics", {"keys": [], "start": "", "end": ""}), ("get_calendar", {"start": "2020-01-01", "end": "2030-01-01"}),
             ("get_rows", {"table": "Orders", "search": "", "filters": [], "columns": [], "sort_by": "", "descending": False, "limit": 200}),
             ("get_rows", {"table": "orders", "search": "", "filters": [], "columns": ["Email", "Phone", "Address"],
                           "sort_by": "", "descending": False, "limit": 5}),
             ("get_rows", {"table": "Support", "search": "Geheimweg", "filters": [], "columns": [], "sort_by": "", "descending": False, "limit": 5}),
             ("summarize_rows", {"table": "Orders", "search": "", "filters": [], "group_by": "Name", "group_dates_by_month": False, "sum_columns": []})]
    calls += [("get_dashboard", {"section": s}) for s in hub_chat.DASH_SECTIONS]
    for name, args in calls:
        out, _ = hub_chat.run_tool(name, args)
        for secret in SECRETS:
            assert secret not in out, (name, secret)
    orders, err = hub_chat.run_tool(*calls[5])
    assert not err and "HCG-1001" in orders and "Kim Customer" in orders
    # filtering on a private column is refused like an unknown column
    out, err = hub_chat.run_tool("get_rows", {"table": "Orders", "search": "", "filters": [{"column": "Email", "op": "contains", "value": "@"}],
                                              "columns": [], "sort_by": "", "descending": False, "limit": 5})
    assert err and "customer@" not in out
    # what goes to the model before any tool: tools + system carry nothing secret
    system, tools = hub_chat.build_request(hub_chat.HAIKU)
    blob = json.dumps([system, tools])
    assert not any(secret in blob for secret in SECRETS)


def test_rows_filters_sort_and_summaries():
    for d, ch, net in [("2026-10-03", "Convention", 40), ("2026-11-02", "Convention", 90), ("2026-11-20", "Webshop", 25)]:
        add("sales", Date=d, Channel=ch, SKU="X", Units=1, **{"Gross EUR": net})
    out = json.loads(hub_chat.run_tool("get_rows", {"table": "Sales", "search": "", "columns": ["Date", "Net EUR"],
                                                    "filters": [{"column": "Date", "op": "gte", "value": "2026-11-01"}],
                                                    "sort_by": "Net EUR", "descending": True, "limit": 1})[0])
    assert out["matching_rows"] == 2 and out["rows"] == [{"_id": out["rows"][0]["_id"], "Date": "2026-11-02", "Net EUR": 90.0}]
    assert "more rows match" in out["note"]
    s = json.loads(hub_chat.run_tool("summarize_rows", {"table": "sales", "search": "", "filters": [], "group_by": "Date",
                                                        "group_dates_by_month": True, "sum_columns": ["Net EUR"]})[0])
    assert s["groups"] == {"2026-10": {"rows": 1, "Net EUR": 40.0}, "2026-11": {"rows": 2, "Net EUR": 115.0}}
    out, err = hub_chat.run_tool("get_rows", {"table": "Nope", "search": "", "filters": [], "columns": [], "sort_by": "",
                                              "descending": False, "limit": 5})
    assert err and "list_tables" in out
    out, err = hub_chat.run_tool("GET_ROWS", {"table": "Sales", "search": "", "filters": [], "columns": [], "sort_by": "",
                                              "descending": False, "limit": 5})
    assert not err   # a near-miss tool name still runs
    big = "x" * 30000
    add("checklist", Task="Long", Notes=big)
    out, _ = hub_chat.run_tool("get_rows", {"table": "Checklist", "search": "", "filters": [], "columns": [], "sort_by": "",
                                            "descending": False, "limit": 5})
    assert "TRUNCATED" in out and len(out) < hub_chat.TOOL_RESULT_CHARS + 300


def test_knowledge_pack():
    doc = "# Generation Ship rules\n\n## Hand limit\nAt Cleanup, recycle down to 6 cards.\n\n## Scoring\nStars score at the end.\n"
    r = client.put("/v1/hub/chat/knowledge", json={"docs": [{"name": "gs-rules", "title": "Generation Ship rule book", "text": doc}],
                                                    "replace": True}, headers=H)
    assert r.status_code == 200 and r.json()["docs"] == ["gs-rules"]
    assert client.put("/v1/hub/chat/knowledge", json={"docs": [{"name": "../etc", "text": "x"}]}, headers=H).status_code == 400
    listing = client.get("/v1/hub/chat/knowledge", headers=H).json()["docs"]
    assert listing[0]["name"] == "gs-rules" and listing[0]["chars"] == len(doc) and "text" not in listing[0]
    hits = json.loads(hub_chat.run_tool("search_knowledge", {"query": "hand limit", "doc": ""})[0])
    assert hits["results"][0]["section"] == "Hand limit" and hits["results"][0]["start_line"] == 3
    page, err = hub_chat.run_tool("read_knowledge", {"doc": "gs-rules", "start_line": 3})
    assert not err and page.splitlines()[1] == "## Hand limit" and "recycle down to 6" in page
    _, err = hub_chat.run_tool("read_knowledge", {"doc": "nope", "start_line": 1})
    assert err
    system, _ = hub_chat.build_request(hub_chat.SONNET)
    assert "gs-rules: Generation Ship rule book" in system[0]["text"]
    # replace drops the others
    client.put("/v1/hub/chat/knowledge", json={"docs": [{"name": "other", "title": "Other", "text": "x"}], "replace": True}, headers=H)
    assert [d["name"] for d in client.get("/v1/hub/chat/knowledge", headers=H).json()["docs"]] == ["other"]


def test_the_cached_prefix_is_stable():
    a = json.dumps(hub_chat.build_request(hub_chat.HAIKU), sort_keys=True)
    time.sleep(0.01)
    b = json.dumps(hub_chat.build_request(hub_chat.HAIKU), sort_keys=True)
    assert a == b
