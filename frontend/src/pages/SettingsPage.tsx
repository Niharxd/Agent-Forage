import { useEffect, useState } from "react";
import { Activity, KeyRound, MoonStar, Palette, RefreshCw, ShieldCheck, SunMedium, Trash2 } from "lucide-react";
import { Dropdown } from "../components/Dropdown";
import { PageHeader } from "../components/PageHeader";
import { themeOptions } from "../data/demoData";
import { useTheme } from "../theme/ThemeContext";
import { apiBaseUrl } from "../api/config";

type Usage = {
  period_days: number; user_executions: number; workspace_executions: number;
  user_limit: number; workspace_limit: number; user_remaining: number; workspace_remaining: number;
  user_active: number; workspace_active: number; user_concurrency_limit: number; workspace_concurrency_limit: number;
};
type Credential = { provider: string; configured: boolean; created_at: string | null; updated_at: string | null };

async function readError(response: Response) {
  try { const body = await response.json(); return body.detail?.message ?? body.detail ?? "Request failed."; }
  catch { return "Request failed."; }
}

export default function SettingsPage({ canManageCredentials = true }: { canManageCredentials?: boolean }) {
  const { theme, setTheme } = useTheme();
  const [usage, setUsage] = useState<Usage | null>(null);
  const [credentials, setCredentials] = useState<Credential[]>([]);
  const [secret, setSecret] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [message, setMessage] = useState<string | null>(null);
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    let active = true;
    setLoading(true); setError(null);
    Promise.all([
      fetch(`${apiBaseUrl}/usage`, { credentials: "include" }).then(async (r) => { if (!r.ok) throw new Error(await readError(r)); return r.json() as Promise<Usage>; }),
      fetch(`${apiBaseUrl}/provider-credentials`, { credentials: "include" }).then(async (r) => { if (!r.ok) throw new Error(await readError(r)); return r.json() as Promise<Credential[]>; }),
    ]).then(([u, c]) => { if (active) { setUsage(u); setCredentials(c); } })
      .catch((reason: unknown) => { if (active) setError(reason instanceof Error ? reason.message : "Settings could not be loaded."); })
      .finally(() => { if (active) setLoading(false); });
    return () => { active = false; };
  }, [refresh]);

  async function saveCredential() {
    if (!secret || saving) return;
    setSaving(true); setError(null); setMessage(null);
    const value = secret;
    setSecret("");
    try {
      const response = await fetch(`${apiBaseUrl}/provider-credentials/openai`, {
        method: "PUT", credentials: "include", headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ credential: value }),
      });
      if (!response.ok) throw new Error(await readError(response));
      setMessage("OpenAI credential saved securely. The value is no longer available in this page.");
      setRefresh((n) => n + 1);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "Credential could not be saved."); }
    finally { setSaving(false); }
  }

  async function deleteCredential() {
    if (!window.confirm("Delete the OpenAI credential for this workspace?")) return;
    setError(null); setMessage(null);
    try {
      const response = await fetch(`${apiBaseUrl}/provider-credentials/openai`, { method: "DELETE", credentials: "include" });
      if (!response.ok) throw new Error(await readError(response));
      setMessage("OpenAI credential deleted."); setRefresh((n) => n + 1);
    } catch (reason) { setError(reason instanceof Error ? reason.message : "Credential could not be deleted."); }
  }

  return <div>
    <PageHeader title="Settings" description="Manage workspace usage, provider access, and appearance." />
    {error && <div role="alert" className="mb-5 flex flex-wrap items-center justify-between gap-3 rounded-xl border border-[var(--error)]/30 bg-[var(--error)]/5 px-4 py-3 text-sm text-[var(--error)]"><span>{error}</span><button className="inline-flex items-center gap-2 rounded-lg border border-[var(--border)] px-3 py-2 text-[var(--text)]" onClick={() => setRefresh((n) => n + 1)}><RefreshCw size={14}/>Retry</button></div>}
    {message && <p role="status" className="mb-5 rounded-xl border border-emerald-500/30 bg-emerald-500/5 px-4 py-3 text-sm text-emerald-700 dark:text-emerald-300">{message}</p>}
    <div className="grid gap-5 xl:grid-cols-[1.2fr_0.8fr]">
      <section className="rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-5">
        <div className="mb-5 flex items-center gap-3"><div className="grid h-10 w-10 place-items-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]"><Activity size={17}/></div><div><h2 className="font-semibold">Usage</h2><p className="text-sm text-[var(--secondary)]">Rolling 30 day execution totals and active runs.</p></div></div>
        {loading ? <p role="status" className="rounded-lg bg-[var(--surface-alt)] p-4 text-sm text-[var(--secondary)]">Loading usage…</p> : usage && <div className="space-y-4">
          <div className="grid gap-3 sm:grid-cols-2">
            <UsageMeter title="Your executions" value={usage.user_executions} limit={usage.user_limit} remaining={usage.user_remaining}/>
            <UsageMeter title="Workspace executions" value={usage.workspace_executions} limit={usage.workspace_limit} remaining={usage.workspace_remaining}/>
          </div>
          <div className="grid gap-3 sm:grid-cols-2"><div className="rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] p-4"><p className="text-xs text-[var(--muted)]">Active executions · you</p><p className="mt-1 text-lg font-semibold">{usage.user_active} <span className="text-sm font-normal text-[var(--secondary)]">of {usage.user_concurrency_limit}</span></p></div><div className="rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] p-4"><p className="text-xs text-[var(--muted)]">Active executions · workspace</p><p className="mt-1 text-lg font-semibold">{usage.workspace_active} <span className="text-sm font-normal text-[var(--secondary)]">of {usage.workspace_concurrency_limit}</span></p></div></div>
          {(usage.user_remaining === 0 || usage.workspace_remaining === 0) && <p className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 text-sm text-amber-700 dark:text-amber-300">The execution quota is reached. New executions can be created when usage falls outside this rolling period.</p>}
        </div>}
      </section>
      <section className="rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-5">
        <div className="mb-4 flex items-center gap-3"><div className="grid h-10 w-10 place-items-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]"><KeyRound size={17}/></div><div><h2 className="font-semibold">Provider credentials</h2><p className="text-sm text-[var(--secondary)]">Keys are encrypted in the workspace and used server side.</p></div></div>
        {loading ? <p role="status" className="text-sm text-[var(--secondary)]">Loading provider status…</p> : credentials.map((credential) => <div key={credential.provider} className="rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] p-4">
          <div className="flex flex-wrap items-center justify-between gap-3"><div><p className="text-sm font-medium">OpenAI</p><p className="mt-1 text-xs text-[var(--secondary)]">{credential.configured ? "Credential configured" : "No credential configured"}</p></div><span className={`rounded-full px-2.5 py-1 text-xs ${credential.configured ? "bg-emerald-500/10 text-emerald-700 dark:text-emerald-300" : "bg-[var(--surface)] text-[var(--muted)]"}`}>{credential.configured ? "Connected" : "Not connected"}</span></div>
          {canManageCredentials && <><label className="mt-4 block text-xs font-medium" htmlFor="openai-key">{credential.configured ? "Replace credential" : "Add credential"}</label><input id="openai-key" type="password" autoComplete="new-password" value={secret} onChange={(event) => setSecret(event.target.value)} placeholder="Enter a new API key" disabled={saving} className="mt-2 w-full rounded-lg border border-[var(--border)] bg-[var(--surface)] px-3 py-2.5 text-sm"/><div className="mt-3 flex flex-wrap gap-2"><button onClick={() => void saveCredential()} disabled={!secret || saving} className="rounded-lg bg-[var(--primary)] px-3 py-2 text-sm font-medium text-white disabled:opacity-50">{saving ? "Saving…" : credential.configured ? "Replace key" : "Save key"}</button>{credential.configured && <button onClick={() => void deleteCredential()} className="inline-flex items-center gap-2 rounded-lg border border-[var(--border)] px-3 py-2 text-sm text-[var(--secondary)]"><Trash2 size={14}/>Delete</button>}</div><p className="mt-3 text-xs leading-relaxed text-[var(--muted)]">The key is never shown again after submission. Replacing it requires entering the new value.</p></>}
        </div>)}
        {!canManageCredentials && <p className="mt-3 text-xs text-[var(--muted)]">Workspace owners and admins can manage provider credentials.</p>}
      </section>
      <section className="rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-5 xl:col-span-2">
        <div className="mb-4 flex items-center gap-3"><div className="grid h-10 w-10 place-items-center rounded-xl bg-[var(--accent-soft)] text-[var(--accent)]"><Palette size={17}/></div><div><h2 className="font-semibold">Appearance</h2><p className="text-sm text-[var(--secondary)]">Choose the theme for this browser.</p></div></div>
        <div className="max-w-sm"><Dropdown label="Theme selection" value={theme} options={themeOptions.map((option) => ({ value: option.value, label: option.label }))} onChange={(value) => setTheme(value as "light" | "dark" | "system")}/></div>
        <div className="mt-4 inline-flex items-center gap-2 rounded-full border border-[var(--border)] px-3 py-1.5 text-xs text-[var(--secondary)]">{theme === "dark" ? <MoonStar size={13}/> : <SunMedium size={13}/>} {theme === "system" ? "System theme" : `${theme} theme`}</div>
      </section>
      <section className="flex items-start gap-3 rounded-2xl border border-[var(--border)] bg-[var(--surface)] p-5 xl:col-span-2"><ShieldCheck size={17} className="mt-0.5 text-[var(--accent)]"/><p className="text-sm leading-relaxed text-[var(--secondary)]">Usage is enforced by PostgreSQL during execution creation and start. Provider token counts are reported only when the provider returns them; unavailable metrics are not estimated.</p></section>
    </div>
  </div>;
}

function UsageMeter({ title, value, limit, remaining }: { title: string; value: number; limit: number; remaining: number }) {
  const percent = Math.min(100, limit ? value / limit * 100 : 0);
  return <div className="rounded-xl border border-[var(--border)] bg-[var(--surface-alt)] p-4"><div className="flex items-baseline justify-between gap-2"><p className="text-xs text-[var(--muted)]">{title}</p><p className="text-xs text-[var(--secondary)]">{remaining} remaining</p></div><p className="mt-2 text-xl font-semibold">{value}<span className="text-sm font-normal text-[var(--secondary)]"> / {limit}</span></p><div className="mt-3 h-1.5 overflow-hidden rounded-full bg-[var(--border)]"><div className="h-full rounded-full bg-[var(--accent)]" style={{ width: `${percent}%` }}/></div></div>;
}
