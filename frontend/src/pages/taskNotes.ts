export const TASK_NOTES_MAX_TASKS = 30;
const maxFileBytes = 64 * 1024;
const maxDrafts = 120;
const maxTitleLength = 140;

export interface TaskNote {
  title: string;
  description: string;
}

const taskMarker = /^( {0,3})(?:#{1,6}|[-+*•–—]|\d{1,3}[.)])\s+(?:\[[ xX]\]\s+)?(\S.*)$/u;

function readBytes(file: File): Promise<ArrayBuffer> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => {
      if (reader.result instanceof ArrayBuffer) resolve(reader.result);
      else reject(new Error("Не удалось открыть файл."));
    };
    reader.onerror = () => reject(new Error("Не удалось открыть файл."));
    reader.onabort = () => reject(new Error("Чтение файла прервано."));
    reader.readAsArrayBuffer(file);
  });
}

function decodeNotes(buffer: ArrayBuffer): string {
  const [first, second] = new Uint8Array(buffer);
  try {
    if (first === 0xff && second === 0xfe) return new TextDecoder("utf-16le", { fatal: true }).decode(buffer);
    if (first === 0xfe && second === 0xff) return new TextDecoder("utf-16be", { fatal: true }).decode(buffer);
    return new TextDecoder("utf-8", { fatal: true }).decode(buffer);
  } catch {
    const bytes = new Uint8Array(buffer);
    if ((first === 0xff && second === 0xfe) || (first === 0xfe && second === 0xff)
      || (first === 0xef && second === 0xbb && bytes[2] === 0xbf)) {
      throw new Error("Не удалось прочитать текст. Сохраните файл в кодировке UTF-8 и попробуйте ещё раз.");
    }
    return new TextDecoder("windows-1251").decode(buffer);
  }
}

function makeDraft(heading: string, body: string[]): TaskNote {
  const text = heading.trim().replace(/\s+/g, " ");
  let title = text.slice(0, maxTitleLength).replace(/[\uD800-\uDBFF]$/, "").trimEnd();
  if (title.length < text.length) {
    const wordBoundary = title.lastIndexOf(" ");
    if (wordBoundary > maxTitleLength / 2) title = title.slice(0, wordBoundary);
  }
  const continuation = text.slice(title.length).trim();
  return { title, description: [continuation, body.join("\n").trim()].filter(Boolean).join("\n") };
}

function plainDrafts(lines: string[]): TaskNote[] {
  const text = lines.join("\n").trim();
  if (!text) return [];
  const paragraphs = text.split(/\n(?:[\t ]*\n)+/);
  if (paragraphs.length === 1) return text.split("\n").filter(line => line.trim()).map(line => makeDraft(line, []));
  return paragraphs.map(paragraph => {
    const [heading, ...body] = paragraph.split("\n");
    return makeDraft(heading, body);
  });
}

export function parseTaskNotes(text: string): TaskNote[] {
  if (/[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x9f]/u.test(text)) {
    throw new Error("Выберите обычный текстовый файл .txt.");
  }
  const lines = text.replace(/^\uFEFF/, "").replace(/\r\n?/g, "\n").split("\n");
  const markers = lines.map(line => taskMarker.exec(line));
  const topIndent = Math.min(...markers.flatMap(marker => marker ? [marker[1].length] : []));
  const drafts: TaskNote[] = [];
  let heading: string | null = null;
  let body: string[] = [];
  for (const [index, line] of lines.entries()) {
    const marker = markers[index];
    if (marker && marker[1].length === topIndent) {
      if (heading === null) drafts.push(...plainDrafts(body));
      else drafts.push(makeDraft(heading, body));
      heading = marker[2];
      body = [];
    } else {
      body.push(line);
    }
  }
  if (heading === null) drafts.push(...plainDrafts(body));
  else drafts.push(makeDraft(heading, body));
  if (!drafts.length) throw new Error("В файле нет заметок для импорта.");
  if (drafts.length > maxDrafts) throw new Error(`В файле больше ${maxDrafts} заметок. Разделите его на несколько файлов.`);
  return drafts;
}

export async function readTaskNotes(file: File): Promise<TaskNote[]> {
  if (!/\.(?:txt|md)$/i.test(file.name)) throw new Error("Выберите текстовый файл .txt или .md.");
  if (file.size > maxFileBytes) throw new Error("Файл больше 64 КБ. Разделите заметки на несколько файлов.");
  return parseTaskNotes(decodeNotes(await readBytes(file)));
}
