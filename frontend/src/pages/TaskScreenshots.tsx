import { useCallback, useEffect, useId, useRef, useState, type ClipboardEvent } from "react";
import { Icon } from "../components/icons";

const imageTypes = new Set(["image/png", "image/jpeg", "image/webp"]);
const mib = 1024 * 1024;

export function useTaskScreenshots(initialFiles: readonly File[] = []) {
  const [files, setFiles] = useState<File[]>(() => [...initialFiles]);
  const [error, setError] = useState<string | null>(null);
  const clear = useCallback(() => { setFiles([]); setError(null); }, []);

  function add(incoming: File[]) {
    const next = [...files, ...incoming];
    if (!incoming.length) return;
    if (next.length > 3) {
      setError("Можно приложить до трёх скриншотов.");
      return;
    }
    if (incoming.some(file => !imageTypes.has(file.type) && (file.type || !/\.(png|jpe?g|webp)$/i.test(file.name)))) {
      setError("Поддерживаются PNG, JPEG и WebP.");
      return;
    }
    if (next.some(file => !file.size || file.size > 4 * mib) || next.reduce((size, file) => size + file.size, 0) > 8 * mib) {
      setError("До 4 МБ на скриншот и 8 МБ на все файлы.");
      return;
    }
    setFiles(next);
    setError(null);
  }

  function onPaste(event: ClipboardEvent<HTMLElement>) {
    const incoming = Array.from(event.clipboardData.files);
    if (!incoming.length) return;
    add(incoming);
    event.preventDefault();
  }

  return {
    files, error, add, onPaste, clear,
    remove(index: number) { setFiles(previous => previous.filter((_, position) => position !== index)); setError(null); },
  };
}

function LocalScreenshot({ file, index, remove, disabled }: { file: File; index: number; remove: () => void; disabled: boolean }) {
  const image = useRef<HTMLImageElement>(null);
  useEffect(() => {
    const reader = new FileReader();
    reader.onload = () => {
      if (image.current && typeof reader.result === "string") image.current.src = reader.result;
    };
    reader.readAsDataURL(file);
    return () => {
      reader.onload = null;
      if (reader.readyState === FileReader.LOADING) reader.abort();
    };
  }, [file]);
  return <li className="task-screenshot-chip">
    <img ref={image} alt="" width="48" height="34" />
    <span title={file.name}>{file.name || "Скриншот " + (index + 1)}</span>
    <button type="button" className="icon-button" aria-label={"Убрать скриншот " + (index + 1)} disabled={disabled} onClick={remove}>
      <Icon name="close" width="15" height="15" />
    </button>
  </li>;
}

export function TaskScreenshots({ input, disabled }: { input: ReturnType<typeof useTaskScreenshots>; disabled: boolean }) {
  const id = useId();
  const [dragging, setDragging] = useState(false);
  return <div className="task-screenshot-input">
    <div className="task-attachment-drop" data-dragging={dragging || undefined} onDragOver={event => {
      if (!event.dataTransfer.types.includes("Files") || disabled) return;
      event.preventDefault();
      event.dataTransfer.dropEffect = "copy";
      setDragging(true);
    }} onDragLeave={() => setDragging(false)} onDrop={event => {
      event.preventDefault();
      setDragging(false);
      if (!disabled) input.add(Array.from(event.dataTransfer.files));
    }}>
      <label htmlFor={id} className="task-attachment-picker">
        <Icon name="upload" width="17" height="17" /><span>Добавить скриншоты</span>
        <input type="file" multiple id={id} accept="image/png,image/jpeg,image/webp" disabled={disabled}
          onChange={event => {
            input.add(Array.from(event.currentTarget.files ?? []));
            event.currentTarget.value = "";
          }} />
      </label>
      <span>Перетащите сюда или вставьте из буфера</span>
    </div>
    {input.error ? <span className="task-file-error" role="alert">{input.error}</span> : null}
    {input.files.length ? <ul className="task-screenshot-list">
      {input.files.map((file, index) => <LocalScreenshot key={file.name + index} file={file} index={index}
        disabled={disabled} remove={() => input.remove(index)} />)}
    </ul> : null}
  </div>;
}

export function useTaskMutationKey() {
  const last = useRef<{ body: string; files: readonly File[]; key: string } | null>(null);
  function keyFor(body: string, files: readonly File[] = []) {
    const previous = last.current;
    if (previous?.body === body && previous.files.length === files.length && previous.files.every((file, index) => file === files[index])) {
      return previous.key;
    }
    const key = crypto.randomUUID();
    last.current = { body, files, key };
    return key;
  }
  return { keyFor, reset: () => { last.current = null; } };
}
