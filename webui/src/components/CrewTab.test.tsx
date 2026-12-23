import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError } from "../api/client";
import { CrewTab } from "./CrewTab";

const cancel = vi.hoisted(() => vi.fn());
const task = vi.hoisted(() => ({ id: "nightly", state: "RUNNING", open_decisions: [], serial_interrupted: false }));
const failure = vi.hoisted(() => ({ isError: false, dataUpdatedAt: 0 }));
afterEach(() => {
  cleanup();
  failure.isError = false;
  failure.dataUpdatedAt = 0;
  task.state = "RUNNING";
  task.serial_interrupted = false;
});

vi.mock("../state/activeWorkspace", () => ({
  useActiveWorkspace: () => ({ activeId: "project" }),
}));
vi.mock("../api/hooks", () => ({
  useCrewTasks: () => ({
    ...failure,
    data: failure.isError && !failure.dataUpdatedAt ? undefined : { tasks: [task] },
  }),
  useCrewMode: () => failure,
  useCrewBearings: () => failure,
  useSetCrewMode: () => ({}),
  useCancelCrewTask: () => ({
    mutateAsync: cancel,
  }),
}));

it("allows cancellation for interrupted serial work only among failed tasks", () => {
  task.state = "FAILED";
  const view = render(<CrewTab />);
  expect(screen.getByRole("button", { name: "Cancel" }).hasAttribute("disabled")).toBe(true);
  task.serial_interrupted = true;
  view.rerender(<CrewTab />);
  expect(screen.getByRole("button", { name: "Cancel" }).hasAttribute("disabled")).toBe(false);
});

it("reports a refused cancellation and enables retry", async () => {
  cancel.mockRejectedValueOnce(new Error("409 task_busy"));
  render(<CrewTab />);
  const button = screen.getByRole("button", { name: "Cancel" });
  fireEvent.click(button);
  expect((await screen.findByRole("alert")).textContent).toMatch(/cancel.*nightly/i);
  expect(button.hasAttribute("disabled")).toBe(false);
});

it("distinguishes initial load failures from empty crew data", () => {
  failure.isError = true;
  render(<CrewTab />);
  for (const name of ["Tasks", "Mode", "Bearings"]) {
    expect(screen.getByText(new RegExp(name + " unavailable"))).toBeTruthy();
  }
  expect(screen.queryByText(/No crew tasks yet|Quiet off|AFK off|No bearings yet/)).toBeNull();
});

it("dates stale cards when a refresh fails", () => {
  failure.isError = true;
  failure.dataUpdatedAt = Date.UTC(2026, 0, 1);
  render(<CrewTab />);
  expect(screen.getByText(/Tasks.*stale/i).textContent).toContain(
    new Date(failure.dataUpdatedAt).toLocaleString(),
  );
  expect(screen.getByRole("button", { name: "Cancel" }).hasAttribute("disabled")).toBe(true);
});

it.each([
  ["merge_pending", "GitHub may still merge this pull request."],
  ["pr_merged", "GitHub already merged this pull request."],
  ["serial_running", "This task is already running on the main tree."],
])("shows the reason cancellation was refused for %s", async (code, message) => {
  cancel.mockRejectedValueOnce(new ApiError(code, message, 409));
  render(<CrewTab />);
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  expect((await screen.findByRole("alert")).textContent).toContain(message);
});
