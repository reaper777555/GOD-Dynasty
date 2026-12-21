import { useEffect, useState, type ClipboardEvent, type FormEvent } from "react";
import { useAuth } from "../auth";
import { Button, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { useOperationWrite, type Operation } from "./operations-api";

const screenshotTypes = ["image/png", "image/jpeg", "image/webp"];
const screenshotLimit = 4 * 1024 * 1024;

type Identity = { identity: { display_name: string; static_id: string } | null };

export function EvidenceForm({ operation, reload }: { operation: Operation; reload: () => Promise<void> }) {
  const { me } = useAuth();
  const identity = useResource<Identity>("/api/me/identity").data?.identity;
  const [file, setFile] = useState<{ image: File; key: string } | null>(null);
  const [preview, setPreview] = useState<string | null>(null);
  const [fileError, setFileError] = useState("");
  const [sent, setSent] = useState<string | null>(null);
  const { write, pending, error } = useOperationWrite();

  useEffect(() => {
    if (!file) { setPreview(null); return; }
    setPreview(null);
    const reader = new FileReader();
    reader.onload = () => { if (typeof reader.result === "string") setPreview(reader.result); };
    reader.readAsDataURL(file.image);
    return () => {
      reader.onload = null;
      if (reader.readyState === FileReader.LOADING) reader.abort();
    };
  }, [file]);

  function choose(candidate: File) {
    if (pending) return;
    if (!screenshotTypes.includes(candidate.type) || !candidate.size || candidate.size > screenshotLimit) {
      setFileError("Подойдёт изображение PNG, JPEG или WebP до 4 МБ.");
      return;
    }
    setFileError("");
    setFile({ image: candidate, key: crypto.randomUUID() });
  }

  function paste(event: ClipboardEvent<HTMLFormElement>) {
    const image = Array.from(event.clipboardData.files).find(value => value.type.startsWith("image/"))
      ?? Array.from(event.clipboardData.items).find(value => value.type.startsWith("image/"))?.getAsFile();
    if (!image) return;
    event.preventDefault();
    choose(image);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const input = new FormData(event.currentTarget);
    const body = String(input.get("body") ?? "").trim();
    if (!body) return;
    const who = identity?.display_name || me?.user.display_name || "Участник GOD";
    const tail = ` · ${who.slice(0, 40)}${identity?.static_id ? ` · #${identity.static_id}` : ""}`;
    const title = `${operation.title.slice(0, 100 - tail.length)}${tail}`;
    const evidence = new FormData();
    evidence.set("category", "feedback");
    evidence.set("operation_id", operation.id);
    evidence.set("title", title);
    evidence.set("body", body);
    if (file) evidence.set("image", file.image);
    const response = await write<{ ticket_id: string }>("/api/me/support", "POST", evidence,
      JSON.stringify([operation.id, title, body, file?.key]));
    if (!response) return;
    setSent(response.ticket_id);
    await reload();
  }

  if (sent) return <Notice tone="success">Задания отправлены. {" "}
    <a className="text-link" href={`/dashboard/support/${encodeURIComponent(sent)}`}>Открыть обращение</a>
  </Notice>;

  return <form className="operation-form operation-evidence" onSubmit={event => void submit(event)} onPaste={paste} aria-busy={pending}>
    <h3>Отправить задания</h3>
    <label>Что вы сделали<textarea name="body" rows={5} maxLength={4000} required disabled={pending}
      onChange={event => event.currentTarget.setCustomValidity(event.currentTarget.value.trim() ? "" : "Опишите выполненные задания.")}
      placeholder="Укажите задания, которые выполнили, и приложите подтверждение." /></label>
    <label>Скриншот <span className="text-muted">· можно вставить Ctrl+V</span><input type="file" accept={screenshotTypes.join(",")}
      disabled={pending} onChange={event => {
        const selected = event.currentTarget.files?.[0];
        if (selected) choose(selected);
        event.currentTarget.value = "";
      }} /></label>
    {file && preview ? <div className="operation-image">
      <img src={preview} alt="Скриншот к отправке" />
      <Button type="button" variant="quiet" disabled={pending} onClick={() => { setFile(null); setFileError(""); }}>Убрать скриншот</Button>
    </div> : null}
    {fileError || error ? <Notice tone="error">{fileError || error}</Notice> : null}
    <div><Button type="submit" disabled={pending}>{pending ? "Отправляем…" : "Отправить на проверку"}</Button></div>
  </form>;
}
