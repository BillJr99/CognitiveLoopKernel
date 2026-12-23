import { useState } from "react";
import { Moon, Plane, RefreshCw, Users, XCircle } from "lucide-react";
import {
  useCancelCrewTask,
  useCrewBearings,
  useCrewMode,
  useCrewTasks,
  useSetCrewMode,
} from "../api/hooks";
import { ApiError } from "../api/client";
import { useActiveWorkspace } from "../state/activeWorkspace";
import type { CrewTask } from "../api/types";
import { Badge, EmptyState, Spinner } from "./common/ui";

function heartbeatText(seconds: number | null): string {
  if (seconds === null || seconds === undefined) return "no heartbeat";
  if (seconds < 60) return `${Math.round(seconds)}s ago`;
  if (seconds < 3600) return `${Math.round(seconds / 60)}m ago`;
  return `${(seconds / 3600).toFixed(1)}h ago`;
}

function stateTone(state: string): "good" | "warn" | "bad" | "brand" | "muted" {
  const value = String(state || "").toUpperCase();
  if (value === "DONE") return "good";
  if (value === "BLOCKED" || value === "DEAD" || value === "CANCELLED") return "bad";
  if (value === "NEEDS_DECISION") return "warn";
  if (value === "CREATED") return "muted";
  return "brand";
}

function isTerminal(state: string): boolean {
  const value = String(state || "").toUpperCase();
  return value === "DONE" || value === "DEAD" || value === "CANCELLED" || value === "MERGED" || value === "PR_MERGED" || value === "PR_CLOSED" || value === "FAILED";
}

function CrewCard({
  task,
  busy,
  onCancel,
}: {
  task: CrewTask;
  busy: boolean;
  onCancel: (id: string) => void;
}) {
  return (
    <div className="card flex flex-col gap-2 p-4">
      <div className="flex items-start justify-between gap-3">
        <div className="min-w-0">
          <div className="truncate text-sm font-semibold text-[var(--color-frost)]">
            {task.title || task.id}
          </div>
          <div className="mt-0.5 text-[11px] text-[var(--color-mist)]">{task.id}</div>
        </div>
        <Badge tone={stateTone(task.state)}>{task.state || task.status}</Badge>
      </div>

      <div className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] text-[var(--color-mist)]">
        <span>shape {task.shape}</span>
        <span>backend {task.backend || "n/a"}</span>
        {task.branch && <span className="truncate">branch {task.branch}</span>}
        <span>heartbeat {heartbeatText(task.heartbeat_age)}</span>
        {task.pr && (
          <a
            href={task.pr}
            target="_blank"
            rel="noreferrer"
            className="text-[var(--color-brand-bright)] hover:underline"
          >
            pull request
          </a>
        )}
      </div>

      {task.serial_interrupted && <p>Interrupted during serial fallback. Check the main tree before retrying.</p>}
      {task.open_decisions.length > 0 && (
        <div className="rounded-lg border border-[var(--color-warn)]/30 bg-[var(--color-warn)]/10 px-3 py-2 text-[11px] text-[var(--color-warn)]">
          {task.open_decisions.join("; ")}
        </div>
      )}

      <div className="flex justify-end">
        <button
          type="button"
          disabled={busy || (isTerminal(task.state) && !task.serial_interrupted)}
          onClick={() => onCancel(task.id)}
          className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--color-line)] px-2.5 py-1 text-[11px] text-[var(--color-mist)] transition-colors hover:border-[var(--color-bad)] hover:text-[var(--color-bad)] disabled:opacity-50"
        >
          <XCircle size={13} />
          Cancel
        </button>
      </div>
    </div>
  );
}

function queryWarning(name: string, query: { isError: boolean; dataUpdatedAt: number }) {
  if (!query.isError) return null;
  return (
    <p role="alert" className="text-sm text-[var(--color-warn)]">
      {query.dataUpdatedAt
        ? `${name} data is stale. Last updated ${new Date(query.dataUpdatedAt).toLocaleString()}.`
        : `${name} unavailable. Try refreshing.`}
    </p>
  );
}

export function CrewTab() {
  const { activeId } = useActiveWorkspace();
  const tasksQuery = useCrewTasks(activeId);
  const { data, isLoading, isRefetching } = tasksQuery;
  const modeQuery = useCrewMode(activeId);
  const bearingsQuery = useCrewBearings(activeId);
  const cancel = useCancelCrewTask(activeId);
  const setMode = useSetCrewMode(activeId);
  const [busyId, setBusyId] = useState<string | null>(null);

  const [cancelError, setCancelError] = useState<string | null>(null);

  if (!activeId) {
    return (
      <EmptyState
        icon={<Users size={22} />}
        title="No workspace selected"
        hint="Pick a workspace to see its crew."
      />
    );
  }
  if (isLoading) {
    return (
      <div className="flex h-full items-center justify-center p-10">
        <Spinner size={22} />
      </div>
    );
  }

  const tasks = data?.tasks ?? [];
  const quiet = Boolean(modeQuery.data?.mode.quiet);
  const afk = Boolean(modeQuery.data?.mode.afk);

  async function handleCancel(taskId: string) {
    setCancelError(null);
    setBusyId(taskId);
    try {
      await cancel.mutateAsync(taskId);
    } catch (error) {
      setCancelError(error instanceof ApiError && ["merge_pending", "pr_merged", "serial_running"].includes(error.code)
        ? error.message
        : `Could not cancel ${taskId}. Refresh the task list and try again.`);
    } finally {
      setBusyId(null);
    }
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-3">
      {queryWarning("Tasks", tasksQuery)}
      {queryWarning("Mode", modeQuery)}
      {queryWarning("Bearings", bearingsQuery)}
      {cancelError && <p role="alert">{cancelError}</p>}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <h2 className="font-display text-lg font-semibold text-[var(--color-frost)]">Crew</h2>
          <span className="text-xs text-[var(--color-mist)]">{data && `${tasks.length} task(s)`}</span>
        </div>
        <div className="flex items-center gap-1.5">
          <button
            type="button"
            disabled={!modeQuery.data || modeQuery.isError}
            onClick={() => setMode.mutate({ quiet: !quiet })}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition-colors ${
              quiet
                ? "border-[var(--color-brand)]/40 bg-[var(--color-brand)]/15 text-[var(--color-brand-bright)]"
                : "border-[var(--color-line)] text-[var(--color-mist)] hover:text-[var(--color-frost)]"
            }`}
          >
            <Moon size={13} />
            {!modeQuery.data ? "Quiet" : quiet ? "Quiet on" : "Quiet off"}
          </button>
          <button
            type="button"
            disabled={!modeQuery.data || modeQuery.isError}
            onClick={() => setMode.mutate({ afk: !afk })}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] transition-colors ${
              afk
                ? "border-[var(--color-brand)]/40 bg-[var(--color-brand)]/15 text-[var(--color-brand-bright)]"
                : "border-[var(--color-line)] text-[var(--color-mist)] hover:text-[var(--color-frost)]"
            }`}
          >
            <Plane size={13} />
            {!modeQuery.data ? "AFK" : afk ? "AFK on" : "AFK off"}
          </button>
          <button
            type="button"
            onClick={() => {
              void tasksQuery.refetch();
              void modeQuery.refetch();
              void bearingsQuery.refetch();
            }}
            className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--color-line)] px-2.5 py-1 text-[11px] text-[var(--color-mist)] transition-colors hover:text-[var(--color-frost)]"
          >
            <RefreshCw size={13} className={isRefetching ? "animate-spin" : undefined} />
            Refresh
          </button>
        </div>
      </div>

      {!data ? null : tasks.length === 0 ? (
        <EmptyState
          icon={<Users size={22} />}
          title="No crew tasks yet"
          hint="Tasks appear here when the fleet is dispatched."
        />
      ) : (
        <div className="grid min-h-0 flex-1 grid-cols-1 content-start gap-3 overflow-auto pr-1 xl:grid-cols-2">
          {tasks.map((task) => (
            <CrewCard
              key={task.id}
              task={task}
              busy={tasksQuery.isError || busyId === task.id}
              onCancel={handleCancel}
            />
          ))}
        </div>
      )}

      <details className="rounded-lg border border-[var(--color-line)] px-3 py-2 text-[11px] text-[var(--color-mist)]">
        <summary className="cursor-pointer font-medium text-[var(--color-frost)]">Bearings</summary>
        <pre className="mt-2 max-h-64 overflow-auto whitespace-pre-wrap font-mono text-[11px] leading-relaxed">
          {bearingsQuery.data?.text}
        </pre>
      </details>
    </div>
  );
}
