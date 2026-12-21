import { expect, it } from "vitest";
import { parseTaskNotes, readTaskNotes } from "./taskNotes";

it("separates top-level items and keeps headings, nested notes, and checkboxes readable", () => {
  expect(parseTaskNotes("1. Сделать импорт\r\nПроверить превью\r\n  - Не потерять описание\r\n\r\n2) Исправить отчёт"))
    .toEqual([
      { title: "Сделать импорт", description: "Проверить превью\n  - Не потерять описание" },
      { title: "Исправить отчёт", description: "" },
    ]);
  expect(parseTaskNotes("- [x] Исправить кнопку\n- [ ] Добавить подсказку").map(draft => draft.title))
    .toEqual(["Исправить кнопку", "Добавить подсказку"]);
});

it("uses blank lines for paragraphs and individual lines for a bare list", () => {
  expect(parseTaskNotes("Проверить роли\nПричина: задержка\n\nУбрать старую подсказку"))
    .toEqual([{ title: "Проверить роли", description: "Причина: задержка" }, { title: "Убрать старую подсказку", description: "" }]);
  expect(parseTaskNotes("Исправить импорт\rПроверить бот").map(draft => draft.title))
    .toEqual(["Исправить импорт", "Проверить бот"]);
});

it("keeps text beyond the title limit and never splits a surrogate pair", () => {
  const longLine = "я".repeat(139) + "🙂 описание";
  const [task] = parseTaskNotes(longLine);
  expect(task.title).toBe("я".repeat(139));
  expect(task.description).toBe("🙂 описание");
});

it("reads UTF-8 BOM, old Notepad Unicode, and Windows-1251 Cyrillic files", async () => {
  const utf8 = await readTaskNotes(new File(["\uFEFFГотово"], "заметки.txt"));
  const utf16 = await readTaskNotes(new File([new Uint8Array([0xff, 0xfe, 0x13, 0x04, 0x3e, 0x04, 0x42, 0x04])], "notes.txt"));
  const windows = await readTaskNotes(new File([new Uint8Array([0xc3, 0xee, 0xf2, 0xee, 0xe2, 0xee])], "notes.txt"));
  expect(utf8[0].title).toBe("Готово");
  expect(utf16[0].title).toBe("Гот");
  expect(windows[0].title).toBe("Готово");
});

it("rejects binary, empty, oversize, or excessive input with an actionable message", async () => {
  expect(() => parseTaskNotes("\0binary")).toThrow("обычный текстовый файл");
  expect(() => parseTaskNotes("\n  \n")).toThrow("нет заметок");
  expect(() => parseTaskNotes(Array(121).fill("Заметка").join("\n"))).toThrow("больше 120");
  await expect(readTaskNotes(new File([new Uint8Array(64 * 1024 + 1)], "notes.txt"))).rejects.toThrow("больше 64 КБ");
  await expect(readTaskNotes(new File(["x"], "notes.exe"))).rejects.toThrow(".txt или .md");
});
