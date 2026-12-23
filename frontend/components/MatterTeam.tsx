"use client";

import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { api } from "@/lib/api";

type Member = { user_id: string; full_name: string; email: string; access: "lead" | "member" | "read_only" };
type Candidate = { id: string; full_name: string; email: string };

const ACCESS_LABEL: Record<Member["access"], string> = {
  lead: "Lead",
  member: "Member",
  read_only: "Read only",
};

/** The matter's team. Only the team (and the Managing Partner) can see this
 *  matter's documents, in the archive and in AI research. Leads and the
 *  Managing Partner can change it. */
export default function MatterTeam({ fileId }: { fileId: string }) {
  const qc = useQueryClient();
  const { data } = useQuery({
    queryKey: ["matter-team", fileId],
    queryFn: () => api(`/api/v1/files/${fileId}/team`),
  });
  const members: Member[] = data?.members || [];
  const candidates: Candidate[] = (data?.candidates || []).filter(
    (c: Candidate) => !members.some((m) => m.user_id === c.id),
  );
  const [pick, setPick] = useState("");
  const [access, setAccess] = useState<Member["access"]>("member");

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ["matter-team", fileId] });
    qc.invalidateQueries({ queryKey: ["archives", fileId] });
  };
  const setMember = useMutation({
    mutationFn: ({ userId, level }: { userId: string; level: Member["access"] }) =>
      api(`/api/v1/files/${fileId}/team/${userId}`, { method: "PUT", body: JSON.stringify({ access: level }) }),
    onSuccess: () => { setPick(""); refresh(); },
  });
  const remove = useMutation({
    mutationFn: (userId: string) => api(`/api/v1/files/${fileId}/team/${userId}`, { method: "DELETE" }),
    onSuccess: refresh,
  });
  const error = (setMember.error || remove.error) as Error | null;

  return (
    <div className="card">
      <h3 className="mb-1 font-display text-lg font-bold text-navy">Matter team</h3>
      <p className="mb-3 text-[11px] text-ink/50">
        Only the team and the Managing Partner can see this matter&apos;s documents, including in AI research.
      </p>
      <div className="space-y-2">
        {members.length === 0 && <p className="text-xs text-ink/50">No one is on this matter&apos;s team yet.</p>}
        {members.map((m) => (
          <div key={m.user_id} className="flex items-center justify-between gap-2 text-sm">
            <span className="min-w-0 truncate" title={m.email}>{m.full_name || m.email}</span>
            {data?.can_manage ? (
              <span className="flex shrink-0 items-center gap-1">
                <select
                  className="input !w-auto !py-0.5 text-xs"
                  value={m.access}
                  onChange={(e) => setMember.mutate({ userId: m.user_id, level: e.target.value as Member["access"] })}
                >
                  {Object.entries(ACCESS_LABEL).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
                </select>
                <button
                  className="text-xs text-red-600 hover:underline"
                  onClick={() => remove.mutate(m.user_id)}
                  disabled={remove.isPending}
                  aria-label={`Remove ${m.full_name || m.email} from the team`}
                >
                  Remove
                </button>
              </span>
            ) : (
              <span className="shrink-0 text-[10px] uppercase text-ink/50">{ACCESS_LABEL[m.access]}</span>
            )}
          </div>
        ))}
      </div>
      {data?.can_manage && candidates.length > 0 && (
        <div className="mt-4 flex gap-2">
          <select className="input min-w-0 flex-1 text-sm" value={pick} onChange={(e) => setPick(e.target.value)}>
            <option value="">Add a colleague…</option>
            {candidates.map((c) => <option key={c.id} value={c.id}>{c.full_name || c.email}</option>)}
          </select>
          <select className="input !w-auto text-sm" value={access}
            onChange={(e) => setAccess(e.target.value as Member["access"])}>
            {Object.entries(ACCESS_LABEL).map(([v, l]) => <option key={v} value={v}>{l}</option>)}
          </select>
          <button className="btn-primary" disabled={!pick || setMember.isPending}
            onClick={() => setMember.mutate({ userId: pick, level: access })}>
            Add
          </button>
        </div>
      )}
      {error && <p className="mt-2 text-xs text-red-600">{error.message}</p>}
    </div>
  );
}
