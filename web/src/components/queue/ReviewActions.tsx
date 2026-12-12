"use client";

import { useRouter } from "next/navigation";
import { useId, useState, useTransition } from "react";
import { patchChangesetDecision } from "@/lib/api";
import { Button } from "@/components/ui/button";

export function ReviewActions({
  slug,
  changesetId,
  userDecision,
  revision,
  compact = false,
}: {
  slug: string;
  changesetId: string;
  userDecision?: string | null;
  revision?: string;
  compact?: boolean;
}) {
  const router = useRouter();
  const reasonId = useId();
  const [reason, setReason] = useState("");
  const [pending, startTransition] = useTransition();
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const approved = userDecision === "proceed";
  const skipped = userDecision === "skip";
  const blocked = userDecision === "blocked";

  async function decide(decision: "proceed" | "skip" | "blocked" | null) {
    setError(null);
    setBusy(true);
    try {
      await patchChangesetDecision(slug, changesetId, decision, reason, revision);
      setReason("");
      startTransition(() => router.refresh());
    } catch (e) {
      setError(e instanceof Error ? e.message : "Failed");
    } finally {
      setBusy(false);
    }
  }

  const disabled = busy || pending;
  const decided = approved || skipped || blocked;

  return (
    <div className={compact ? "mt-2" : "mt-3"}>
      {!decided ? (
        <div className="mb-2">
          <label htmlFor={reasonId} className="block text-xs text-muted">Decision reason</label>
          <textarea
            id={reasonId}
            value={reason}
            onChange={(event) => setReason(event.target.value)}
            rows={2}
            className="mt-1 w-full rounded border border-line bg-paper p-2 text-sm text-ink"
          />
        </div>
      ) : null}
      <div className="flex flex-wrap items-center gap-2">
        {approved ? (
          <>
            <span className="rounded-md border border-emerald-300 bg-emerald-50 px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-emerald-800">
              Approved
            </span>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={disabled}
              onClick={() => void decide(null)}
            >
              Undo
            </Button>
          </>
        ) : skipped || blocked ? (
          <>
            <span className="rounded-md border border-line bg-paper px-2 py-0.5 text-[11px] font-semibold uppercase tracking-wide text-muted">
              {skipped ? "Declined" : "Deferred"}
            </span>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              disabled={disabled}
              onClick={() => void decide(null)}
            >
              Undo
            </Button>
          </>
        ) : (
          <>
            <Button
              type="button"
              size="sm"
              disabled={disabled || !reason.trim()}
              onClick={() => void decide("proceed")}
            >
              Approve
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={disabled || !reason.trim()}
              onClick={() => void decide("skip")}
            >
              Decline
            </Button>
            <Button
              type="button"
              variant="outline"
              size="sm"
              disabled={disabled || !reason.trim()}
              onClick={() => void decide("blocked")}
            >
              Defer
            </Button>
          </>
        )}
      </div>
      {error ? <p role="alert" className="mt-1 text-xs text-danger">{error}</p> : null}

    </div>
  );
}
