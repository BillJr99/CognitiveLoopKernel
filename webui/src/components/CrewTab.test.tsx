import { fireEvent, render, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";
import { CrewTab } from "./CrewTab";

vi.mock("../state/activeWorkspace", () => ({
  useActiveWorkspace: () => ({ activeId: "project" }),
}));
vi.mock("../api/hooks", () => ({
  useCrewTasks: () => ({
    data: { tasks: [{ id: "nightly", state: "RUNNING", open_decisions: [] }] },
  }),
  useCrewMode: () => ({}),
  useCrewBearings: () => ({}),
  useSetCrewMode: () => ({}),
  useCancelCrewTask: () => ({
    mutateAsync: vi.fn().mockRejectedValue(new Error("409 task_busy")),
  }),
}));

it("reports a refused cancellation and enables retry", async () => {
  render(<CrewTab />);
  const button = screen.getByRole("button", { name: "Cancel" });
  fireEvent.click(button);
  expect((await screen.findByRole("alert")).textContent).toMatch(/cancel.*nightly/i);
  expect(button.hasAttribute("disabled")).toBe(false);
});
