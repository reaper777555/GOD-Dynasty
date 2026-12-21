import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { afterEach, expect, it, vi } from "vitest";
import { LocalLibrary } from "./LocalLibrary";

function show(path: string) {
  render(<MemoryRouter initialEntries={[path]}><LocalLibrary /></MemoryRouter>);
  return screen.getByLabelText("Открыть свои файлы");
}

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.unstubAllGlobals();
});

it("reads local text as text, with no network request or HTML interpretation", async () => {
  const request = vi.fn();
  vi.stubGlobal("fetch", request);
  const input = show("/guides.html");
  const source = "<img src=outside onerror=alert(1)>";
  fireEvent.change(input, { target: { files: [new File([source], "manual.md")] } });
  expect(await screen.findByText(source)).toBeInTheDocument();
  expect(screen.queryByRole("img")).not.toBeInTheDocument();
  expect(request).not.toHaveBeenCalled();
  fireEvent.change(screen.getByRole("searchbox"), { target: { value: "absent-name" } });
  expect(screen.getByText("Совпадений нет")).toBeInTheDocument();
  fireEvent.click(screen.getByText("Закрыть свои файлы"));
  expect(screen.queryByText(source)).not.toBeInTheDocument();
});

it("rejects foreign file types before creating any media URL", () => {
  const input = show("/animations");
  fireEvent.change(input, { target: { files: [new File(["test"], "not-a-video.html")] } });
  expect(screen.getByRole("alert")).toHaveTextContent("Часть файлов не открыта");
});

it("zooms a local map and releases the URL when the file is closed", async () => {
  const revoke = vi.fn();
  vi.stubGlobal("URL", class extends URL {
    static createObjectURL = () => "blob:local-map";
    static revokeObjectURL = revoke;
  });
  const input = show("/capture-map");
  fireEvent.change(input, { target: { files: [new File(["map"], "training.webp")] } });
  expect(await screen.findByAltText("training")).toHaveAttribute("src", "blob:local-map");
  fireEvent.click(screen.getByRole("button", { name: "Увеличить" }));
  expect(screen.getByText("150%")).toBeInTheDocument();
  fireEvent.click(screen.getByText("Закрыть свои файлы"));
  await waitFor(() => expect(revoke).toHaveBeenCalledWith("blob:local-map"));
});
