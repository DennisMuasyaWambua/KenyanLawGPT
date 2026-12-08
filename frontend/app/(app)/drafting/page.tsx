"use client";

import { useRef, useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { api, streamDraft } from "@/lib/api";
import { downloadDocx, exportToGoogleDocs, googleDocsConfigured } from "@/lib/export";
import CollabDocs from "@/components/CollabDocs";

// Collaborative documents need the collab (Yjs) sync service. Until it is
// deployed — signalled by baking NEXT_PUBLIC_COLLAB_URL — the tab stays hidden
// rather than showing an editor that can never connect.
const COLLAB_ENABLED = !!process.env.NEXT_PUBLIC_COLLAB_URL;

const DOC_TYPES = [
  { value: "pleading", label: "Pleading (Statement of Claim)" },
  { value: "affidavit", label: "Affidavit" },
  { value: "demand_letter", label: "Demand letter" },
  { value: "contract", label: "Contract / Agreement" },
  { value: "correspondence", label: "Correspondence" },
];

// The [n] numbers a draft actually cites, so unused sources are not presented
// as support for it.
function citedNumbers(text: string): Set<number> {
  const found = new Set<number>();
  // Up to three digits: "[2013] eKLR" is a law report year, not a source.
  for (const m of Array.from(text.matchAll(/\[(\d{1,3}(?:\s*,\s*\d{1,3})*)\]/g)))
    m[1].split(",").forEach((n) => found.add(Number(n)));
  return found;
}

export default function DraftingPage() {
  const [mode, setMode] = useState<"ai" | "docs">("ai");
  const [docType, setDocType] = useState("demand_letter");
  const [fileId, setFileId] = useState("");
  const [instructions, setInstructions] = useState("");
  const [contextQuery, setContextQuery] = useState("");
  const [opposingParty, setOpposingParty] = useState("");
  const [warnings, setWarnings] = useState<string[]>([]);
  const [draftId, setDraftId] = useState("");
  const [savedText, setSavedText] = useState("");
  const [saving, setSaving] = useState(false);
  const [output, setOutput] = useState("");
  const [citations, setCitations] = useState<any[]>([]);
  const [streaming, setStreaming] = useState(false);
  const [error, setError] = useState("");
  const [exporting, setExporting] = useState<"" | "docx" | "gdoc">("");
  const [exportError, setExportError] = useState("");
  const outRef = useRef<HTMLTextAreaElement>(null);
  const queryClient = useQueryClient();

  // A stable, human-readable name for the exported file / Google Doc.
  function exportName(): string {
    const label = DOC_TYPES.find((d) => d.value === docType)?.value || "draft";
    const stamp = new Date().toISOString().slice(0, 10);
    return `${label}-${stamp}`;
  }

  async function onDownloadDocx() {
    setExportError(""); setExporting("docx");
    try {
      await downloadDocx(output, exportName());
    } catch (e: any) {
      setExportError(e?.message || "Could not build the .docx");
    } finally {
      setExporting("");
    }
  }

  async function onExportGoogleDocs() {
    setExportError(""); setExporting("gdoc");
    try {
      const url = await exportToGoogleDocs(output, exportName());
      window.open(url, "_blank", "noopener");
    } catch (e: any) {
      setExportError(e?.message || "Could not export to Google Docs");
    } finally {
      setExporting("");
    }
  }

  const { data: filesData } = useQuery({ queryKey: ["files", ""], queryFn: () => api("/api/v1/files") });

  const { data: draftsData } = useQuery({ queryKey: ["drafts"], queryFn: () => api("/api/v1/drafts") });

  const unsaved = !!draftId && !streaming && output !== savedText;
  const mayDiscard = () => !unsaved || window.confirm("Discard your unsaved edits to this draft?");

  async function start() {
    if (!mayDiscard()) return;
    setOutput(""); setCitations([]); setWarnings([]); setDraftId(""); setError(""); setStreaming(true);
    let text = "";
    await streamDraft(
      { doc_type: docType, instructions, file_id: fileId || undefined,
        context_query: contextQuery || undefined, opposing_party: opposingParty || undefined },
      (t) => {
        text += t;
        setOutput(text);
        outRef.current?.scrollTo({ top: outRef.current.scrollHeight });
      },
      (done) => {
        setCitations(done.citations || []); setWarnings(done.warnings || []);
        setDraftId(done.draft_id || ""); setSavedText(text); setStreaming(false);
        queryClient.invalidateQueries({ queryKey: ["drafts"] });
      },
      (msg) => { setError(msg); setStreaming(false); }
    );
    setStreaming(false);
  }

  function openDraft(d: any) {
    if (!mayDiscard()) return;
    setDraftId(d.id); setDocType(d.doc_type); setOutput(d.content); setSavedText(d.content);
    setCitations(d.citations || []); setWarnings(d.warnings || []); setError(""); setExportError("");
  }

  async function saveEdits() {
    setExportError(""); setSaving(true);
    try {
      await api(`/api/v1/drafts/${draftId}`, { method: "PUT", body: JSON.stringify({ content: output }) });
      setSavedText(output);
      queryClient.invalidateQueries({ queryKey: ["drafts"] });
    } catch (e: any) {
      setExportError(e?.message || "Could not save your edits");
    } finally {
      setSaving(false);
    }
  }

  const cited = citedNumbers(output);
  // Checked against the text as it is now, so the warning follows the edits.
  const unknown = Array.from(cited).filter((n) => n < 1 || n > citations.length).sort((a, b) => a - b);
  const notices = warnings.filter((w) => !w.startsWith("The draft cites "));
  if (!streaming && unknown.length > 0)
    notices.push(`The draft cites ${unknown.map((n) => `[${n}]`).join(", ")}, which matches no source. Do not rely on those citations.`);

  return (
    <div className="flex h-[calc(100vh-6rem)] flex-col">
      {COLLAB_ENABLED && <div className="mb-3 flex gap-1 self-start rounded-lg bg-navy/5 p-1">
        <button
          className={`rounded-md px-4 py-1.5 text-sm font-semibold transition ${
            mode === "ai" ? "bg-white text-navy shadow-sm" : "text-navy/60 hover:text-navy"
          }`}
          onClick={() => setMode("ai")}
        >
          AI Drafting
        </button>
        <button
          className={`rounded-md px-4 py-1.5 text-sm font-semibold transition ${
            mode === "docs" ? "bg-white text-navy shadow-sm" : "text-navy/60 hover:text-navy"
          }`}
          onClick={() => setMode("docs")}
        >
          Documents
        </button>
      </div>}

      {COLLAB_ENABLED && mode === "docs" ? (
        <div className="flex-1 overflow-y-auto">
          <CollabDocs />
        </div>
      ) : (
    <div className="grid min-h-0 flex-1 grid-cols-1 gap-6 lg:grid-cols-5">
      <div className="lg:col-span-2 overflow-y-auto">
        <h2 className="font-display text-3xl font-bold text-navy">Drafting</h2>
        <div className="card mt-4 space-y-3">
          <div>
            <label className="label">Document type</label>
            <select className="input" value={docType} onChange={(e) => setDocType(e.target.value)}>
              {DOC_TYPES.map((d) => <option key={d.value} value={d.value}>{d.label}</option>)}
            </select>
          </div>
          <div>
            <label className="label">File (grounds parties &amp; facts)</label>
            <select className="input" value={fileId} onChange={(e) => setFileId(e.target.value)}>
              <option value="">— none —</option>
              {(filesData?.files || []).map((m: any) => (
                <option key={m.id} value={m.id}>{m.reference} — {m.title}</option>
              ))}
            </select>
          </div>
          <div>
            <label className="label">Other party / recipient (optional)</label>
            <input className="input" value={opposingParty} onChange={(e) => setOpposingParty(e.target.value)}
              placeholder="e.g. Beta Estates Ltd" />
          </div>
          <div>
            <label className="label">Instructions</label>
            <textarea className="input" rows={5} value={instructions}
              onChange={(e) => setInstructions(e.target.value)}
              placeholder="Demand letter to the employer for unpaid terminal dues following unfair termination; 14 days to comply…" />
          </div>
          <div>
            <label className="label">Legal grounding query (optional)</label>
            <input className="input" value={contextQuery} onChange={(e) => setContextQuery(e.target.value)}
              placeholder="unfair termination remedies Employment Act" />
          </div>
          {error && <p className="text-sm text-red-600">{error}</p>}
          <button className="btn-gold w-full" onClick={start} disabled={streaming || !instructions.trim()}>
            {streaming ? "Drafting (streaming)…" : "Generate draft"}
          </button>
        </div>
        {citations.length > 0 && (
          <div className="card mt-4">
            <p className="mb-1 text-xs font-bold uppercase tracking-wide text-navy/60">Sources</p>
            <p className="mb-2 text-[10px] text-ink/50">Check that each cited source supports the point.</p>
            {citations.map((c, i) => (
              <p key={i} className={`text-xs ${cited.has(i + 1) ? "" : "opacity-50"}`}>
                <span className="mr-1 font-bold text-navy/60">[{i + 1}]</span>
                <span className={c.source_type === "SOURCE_TYPE_PUBLIC" ? "badge-public" : "badge-private"}>
                  {c.source_type === "SOURCE_TYPE_PUBLIC" ? "public" : "private"}
                </span>{" "}
                {c.citation || c.source_id}
                {!cited.has(i + 1) && <span className="ml-1 text-[10px]">(not cited)</span>}
              </p>
            ))}
          </div>
        )}
        {(draftsData?.drafts || []).length > 0 && (
          <div className="card mt-4">
            <p className="mb-2 text-xs font-bold uppercase tracking-wide text-navy/60">Saved drafts</p>
            <div className="max-h-48 overflow-y-auto">
              {draftsData.drafts.map((d: any) => (
                <button key={d.id} onClick={() => openDraft(d)} disabled={streaming}
                  className={`block w-full text-left text-xs hover:underline ${d.id === draftId ? "font-bold" : ""}`}>
                  {d.title} · {new Date(d.updated_at || d.created_at).toLocaleString()}
                </button>
              ))}
            </div>
          </div>
        )}
      </div>
      <div className="lg:col-span-3">
        <div className="card flex h-full flex-col !bg-white">
          <div className="mb-2 flex items-center justify-between gap-2">
            <p className="text-xs font-bold uppercase tracking-wide text-navy/60">
              Draft {streaming && <span className="text-gold-dim">· streaming…</span>}
            </p>
            {output && !streaming && (
              <div className="flex items-center gap-2">
                {draftId && (
                  <button className="btn-outline text-xs" onClick={saveEdits} disabled={saving || !unsaved || !output}>
                    {saving ? "Saving…" : unsaved ? "Save edits" : "Saved"}
                  </button>
                )}
                <button className="btn-outline text-xs" onClick={onDownloadDocx}
                  disabled={!!exporting}>
                  {exporting === "docx" ? "Preparing…" : "Download .docx"}
                </button>
                {googleDocsConfigured() && (
                  <button className="btn-outline text-xs" onClick={onExportGoogleDocs}
                    disabled={!!exporting}>
                    {exporting === "gdoc" ? "Exporting…" : "Open in Google Docs"}
                  </button>
                )}
              </div>
            )}
          </div>
          {exportError && <p className="mb-2 text-xs text-red-600">{exportError}</p>}
          {notices.map((w) => (
            <p key={w} className="mb-2 rounded bg-red-50 px-2 py-1 text-xs font-semibold text-red-700">{w}</p>
          ))}
          <textarea ref={outRef} value={output} readOnly={streaming} aria-label="Draft text"
            onChange={(e) => setOutput(e.target.value)}
            placeholder="The draft will stream here token by token."
            className="w-full flex-1 resize-none overflow-y-auto border-0 bg-transparent font-display text-sm leading-relaxed text-ink focus:outline-none" />
        </div>
      </div>
    </div>
      )}
    </div>
  );
}
