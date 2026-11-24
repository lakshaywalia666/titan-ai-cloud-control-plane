"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import { apiRequest, type Connection } from "./api-client";

type Usage = { id: number; created_at: string; model: string; input_tokens: number; output_tokens: number; estimated_cost: number };
type Budget = { used: number; limit: number; remaining: number };
type Citation = { citation: { source_id: string; document_version: number; chunk_id: string }; content: string };

export default function AIPlayground({ connection, projectId, canGenerate }: { connection: Connection | null; projectId: string; canGenerate: boolean }) {
  const [selectedMode, setMode] = useState("chat");
  const mode = canGenerate ? selectedMode : "search";
  const [answer, setAnswer] = useState("");
  const [citations, setCitations] = useState<Citation[]>([]);
  const [history, setHistory] = useState<Usage[]>([]);
  const [budget, setBudget] = useState<Budget | null>(null);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");

  const reload = useCallback(async (signal?: AbortSignal) => {
    if (!connection || !projectId) return;
    const options = { method: "POST", body: { project_id: projectId }, signal };
    const [nextBudget, nextHistory] = await Promise.all([
      apiRequest<Budget>(connection, "aiUrl", "/v1/budgets", options),
      apiRequest<{ items: Usage[] }>(connection, "aiUrl", "/v1/usage/history", options),
    ]);
    if (!signal?.aborted) {
      setBudget(nextBudget);
      setHistory(nextHistory.items);
    }
  }, [connection, projectId]);

  useEffect(() => {
    const request = new AbortController();
    void Promise.resolve().then(() => reload(request.signal)).catch((problem: Error) => {
      if (!request.signal.aborted) setError(problem.message);
    });
    return () => request.abort();
  }, [reload]);

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    const query = String(form.get("query")).trim();
    setPending(true);
    setAnswer("");
    setCitations([]);
    setError("");
    try {
      if (!connection) {
        if (mode === "chat") setAnswer("Demo response: TITAN routes an authorized request to its configured model and records token usage.");
        else setCitations([{ citation: { source_id: "Service health runbook", document_version: 1, chunk_id: "demo-health" }, content: "Check the readiness endpoint before promoting a new deployment." }]);
      } else if (mode === "chat") {
        const model = String(form.get("model") ?? "").trim();
        const result = await apiRequest<{ choices: { message: { content: string } }[] }>(connection, "aiUrl", "/v1/chat/completions", {
          method: "POST", body: { project_id: projectId, messages: [{ role: "user", content: query }], max_tokens: 256, ...(model ? { model } : {}) },
        });
        setAnswer(result.choices[0]?.message.content ?? "The model returned an empty response.");
        await reload();
      } else {
        const result = await apiRequest<{ items: Citation[] }>(connection, "aiUrl", "/v1/knowledge/search", {
          method: "POST", body: { project_id: projectId, query, knowledge_base_id: String(form.get("base")), limit: 5 },
        });
        setCitations(result.items);
        if (!result.items.length) setAnswer("No accessible documents matched this query.");
      }
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "The AI request failed.");
    } finally {
      setPending(false);
    }
  }

  return <section className="feature-layout" aria-label="AI playground">
    <article className="panel feature-section">
      <h2>AI playground</h2>
      <p>{connection ? "Send a prompt to a permitted model or search a project knowledge base." : "Try a sample response or citation without connecting an API."}</p>
      <form className="feature-form" onSubmit={submit}>
        <label>Mode<select value={mode} onChange={(event) => setMode(event.target.value)}><option value="chat" disabled={!canGenerate}>Model chat</option><option value="search">Knowledge search</option></select></label>
        {mode === "chat" ? <label>Model (optional)<input name="model" placeholder="Use routing policy" /></label> : <label>Knowledge base<input name="base" defaultValue={connection ? "" : "runbooks"} required /></label>}
        <label className="feature-wide">{mode === "chat" ? "Prompt" : "Search query"}<textarea name="query" rows={4} maxLength={8000} required /></label>
        <button className="primary-button" disabled={pending || Boolean(connection && !projectId)}>{mode === "chat" ? "Send prompt" : "Search knowledge"}</button>
      </form>
      {error && <p className="error-banner" role="alert">{error}</p>}
      {answer && <pre className="feature-output" role="status">{answer}</pre>}
      {citations.map((item) => <blockquote className="feature-output" key={item.citation.chunk_id}><cite>{item.citation.source_id} · v{item.citation.document_version}</cite><p>{item.content}</p></blockquote>)}
    </article>
    <article className="panel feature-section">
      <h2>Project usage history</h2>
      {budget && <p>{budget.used.toLocaleString()} tokens used · {budget.remaining.toLocaleString()} remaining of {budget.limit.toLocaleString()}</p>}
      {!history.length && <p>{connection ? "No completed model requests for this project." : "Connect TITAN to see persistent usage for your project."}</p>}
      {history.length > 0 && <ul className="feature-list">{history.map((item) => <li key={item.id}><strong>{item.model}</strong><span>{item.input_tokens} input / {item.output_tokens} output</span><time dateTime={item.created_at}>{item.created_at.slice(0, 10)}</time><span>${item.estimated_cost.toFixed(6)} estimated</span></li>)}</ul>}
    </article>
  </section>;
}
