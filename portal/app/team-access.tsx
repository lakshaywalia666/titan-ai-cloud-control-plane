"use client";

import { FormEvent, useCallback, useEffect, useState } from "react";
import { apiRequest, type Connection } from "./api-client";

type Member = { email: string; role: string; accepted: boolean };
type Credential = { id: string; label: string; role: string; expires_at: number };

export default function TeamAccess({ connection, projectId }: { connection: Connection; projectId: string }) {
  const [members, setMembers] = useState<Member[]>([]);
  const [tokens, setTokens] = useState<Credential[]>([]);
  const [newToken, setNewToken] = useState("");
  const [error, setError] = useState("");
  const [pending, setPending] = useState(false);
  const path = `/v1/projects/${projectId}`;

  const load = useCallback(async (signal?: AbortSignal) => {
    const [people, credentials] = await Promise.all([
      apiRequest<{ items: Member[] }>(connection, "controlUrl", `${path}/members`, { signal }),
      apiRequest<{ items: Credential[] }>(connection, "controlUrl", `${path}/tokens`, { signal }),
    ]);
    if (!signal?.aborted) { setMembers(people.items); setTokens(credentials.items); }
  }, [connection, path]);

  useEffect(() => {
    const request = new AbortController();
    void Promise.resolve().then(() => load(request.signal)).catch((problem: Error) => {
      if (!request.signal.aborted) setError(problem.message);
    });
    return () => request.abort();
  }, [load]);

  async function mutate(work: () => Promise<unknown>) {
    setPending(true);
    setError("");
    try { await work(); await load(); }
    catch (problem) { setError(problem instanceof Error ? problem.message : "Team request failed."); }
    finally { setPending(false); }
  }

  function invite(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void mutate(() => apiRequest(connection, "controlUrl", `${path}/members`, {
      method: "POST", body: { email: form.get("email"), role: form.get("role") },
    }));
  }

  function issue(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = new FormData(event.currentTarget);
    void mutate(async () => {
      setNewToken("");
      const result = await apiRequest<{ token: string }>(connection, "controlUrl", `${path}/tokens`, {
        method: "POST", body: { label: form.get("label"), role: form.get("role"), hours: Number(form.get("hours")) },
      });
      setNewToken(result.token);
    });
  }

  return <section className="feature-layout" aria-label="Team access">
    {error && <p className="error-banner" role="alert">{error}</p>}
    <article className="panel feature-section">
      <h2>Project members</h2>
      <p>Invite a teammate by verified identity-provider email. Share your portal URL so they can sign in.</p>
      <form className="feature-form" onSubmit={invite}>
        <label>Email<input name="email" type="email" required /></label>
        <label>Project role<select name="role"><option value="viewer">Viewer</option><option value="developer">Developer</option></select></label>
        <button className="primary-button" disabled={pending}>Save invitation or role</button>
      </form>
      {members.length > 0 && <ul className="feature-list">{members.map((member) => <li key={member.email}>
        <strong>{member.email}</strong><span>{member.role} · {member.accepted ? "Active" : "Invited"}</span>
        <button className="quiet-button" type="button" disabled={pending} onClick={() => void mutate(() => apiRequest(connection, "controlUrl", `${path}/members`, { method: "DELETE", body: { email: member.email } }))}>Remove</button>
      </li>)}</ul>}
    </article>
    <article className="panel feature-section">
      <h2>Automation tokens</h2>
      <form className="feature-form" onSubmit={issue}>
        <label>Label<input name="label" required maxLength={80} /></label>
        <label>Project role<select name="role"><option value="viewer">Viewer</option><option value="developer">Developer</option></select></label>
        <label>Expires in hours<input name="hours" type="number" min={1} max={720} defaultValue={24} required /></label>
        <button className="primary-button" disabled={pending}>Issue token</button>
      </form>
      {newToken && <div className="feature-section"><label>Copy the token now. It is displayed once.<input readOnly value={newToken} onFocus={(event) => event.target.select()} /></label><button className="quiet-button" type="button" onClick={() => setNewToken("")}>Hide token</button></div>}
      {tokens.length > 0 && <ul className="feature-list">{tokens.map((token) => <li key={token.id}>
        <strong>{token.label}</strong><span>{token.role} · expires {new Date(token.expires_at * 1000).toISOString().slice(0, 16).replace("T", " ")} UTC</span>
        <button className="quiet-button" type="button" disabled={pending} onClick={() => void mutate(() => apiRequest(connection, "controlUrl", `${path}/tokens/${token.id}`, { method: "DELETE" }))}>Revoke</button>
      </li>)}</ul>}
    </article>
  </section>;
}
