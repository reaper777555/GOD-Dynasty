import { useState, type FormEvent } from "react";
import { apiRequest, ApiError, jsonMutation } from "../api/client";
import { useAuth } from "../auth";
import { ImagePreview } from "../components/ImagePreview";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle } from "../components/ui";
import { useResource } from "../hooks";
import { getErrorMessage } from "../lib";
import "./knowledge-base.css";

interface KnowledgeCard {
  id: string;
  title: string;
  description: string;
  image_url: string | null;
  version: number;
}

interface KnowledgeChannel {
  channel_id: string;
  name: string;
  cards: KnowledgeCard[];
}

interface KnowledgeCatalog {
  channels: KnowledgeChannel[];
}

const endpoint = "/api/admin/knowledge";
const titleLimit = 160;
const descriptionLimit = 3800;
const imageLimit = 1500;
const discordImageHosts = new Set(["cdn.discordapp.com", "media.discordapp.net"]);

function validImageUrl(value: string, approvedChannels: string[]): boolean {
  if (!value) return true;
  try {
    const url = new URL(value);
    if (url.protocol !== "https:" || url.username || url.password || url.port || url.hash) return false;
    if (discordImageHosts.has(url.hostname)) {
      const attachment = url.pathname.match(/^\/attachments\/([0-9]+)\/[0-9]+\/[^/]+\.(?:jpe?g|png|gif|webp)$/iu);
      return Boolean(attachment && approvedChannels.includes(attachment[1]));
    }
    return url.origin === location.origin &&
      (url.pathname === "/community.svg" || /^\/api\/me\/knowledge\/media\/[0-9a-f-]{36}$/u.test(url.pathname)) && !url.search;
  } catch {
    return false;
  }
}

export function KnowledgeBasePage() {
  const { me } = useAuth();
  if (!me?.permissions.leadership && !me?.permissions.superadmin) {
    return <Notice tone="error">Карточки базы знаний редактирует руководство GOD Dynasty.</Notice>;
  }
  return <KnowledgeWorkspace />;
}

function KnowledgeWorkspace() {
  const catalog = useResource<KnowledgeCatalog>(endpoint);
  const [channelId, setChannelId] = useState("");
  const [cardId, setCardId] = useState("");
  const [draft, setDraft] = useState<KnowledgeCard | null>(null);
  const [savedCards, setSavedCards] = useState<Record<string, KnowledgeCard[]>>({});
  const channels = catalog.data?.channels ?? [];
  const channel = channels.find((item) => item.channel_id === channelId) ?? channels[0];
  const localCards = channel ? savedCards[channel.channel_id] ?? [] : [];
  const cards = channel ? [
    ...channel.cards.map((card) => localCards.find((local) => local.id === card.id && local.version > card.version) ?? card),
    ...localCards.filter((local) => !channel.cards.some((card) => card.id === local.id)),
  ] : [];
  const selected = [ ...(draft ? [draft] : []), ...cards ].find((card) => card.id === cardId) ?? cards[0];

  function rememberCard(ownerChannel: string, card: KnowledgeCard) {
    setSavedCards((current) => ({ ...current, [ownerChannel]: [
      ...(current[ownerChannel] ?? []).filter((entry) => entry.id !== card.id), card,
    ] }));
    setDraft((current) => current?.id === card.id ? null : current);
  }

  function startCard() {
    const id = crypto.randomUUID();
    setDraft({ id, title: "", description: "", image_url: null, version: 0 });
    setCardId(id);
  }

  return (
    <div className="knowledge-workspace">
      <PageTitle title="База знаний" />
      {!catalog.data && catalog.loading ? <LoadingState label="Загружаем карточки" /> : null}
      {catalog.error ? <ErrorState message={catalog.error} onRetry={() => void catalog.reload()} /> : null}
      {catalog.data && !channel ? <EmptyState title="Нет доступных каналов">Каналы появятся после настройки базы знаний в Discord.</EmptyState> : null}
      {channel ? <>
        <div className="panel knowledge-controls">
          <label><span>Раздел форума</span><select value={channel.channel_id} onChange={(event) => {
            setChannelId(event.currentTarget.value);
            setCardId("");
            setDraft(null);
          }}>
            {channels.map((item) => <option key={item.channel_id} value={item.channel_id}>{item.name}</option>)}
          </select></label>
          <label><span>Карточка</span><select value={selected?.id ?? ""} disabled={!selected} onChange={(event) => setCardId(event.currentTarget.value)}>
            {!selected ? <option value="">Пока пусто</option> : null}
            {cards.map((card) => <option key={card.id} value={card.id}>{card.title}</option>)}
            {draft ? <option value={draft.id}>Новая карточка</option> : null}
          </select></label>
          <Button variant="secondary" type="button" onClick={startCard} disabled={Boolean(draft)}>Новая карточка</Button>
        </div>
        {selected ? <KnowledgeCardEditor key={`${channel.channel_id}/${selected.id}`} channel={channel} card={selected}
          approvedImageChannels={channels.map((item) => item.channel_id)} onSaved={rememberCard} />
          : <EmptyState title="В канале ещё нет карточек">Создайте первую карточку с текстом или изображением.</EmptyState>}
      </> : null}
    </div>
  );
}

function KnowledgeCardEditor({ channel, card, approvedImageChannels, onSaved }: {
  channel: KnowledgeChannel;
  card: KnowledgeCard;
  approvedImageChannels: string[];
  onSaved: (channelId: string, card: KnowledgeCard) => void;
}) {
  const [original, setOriginal] = useState(card);
  const [draft, setDraft] = useState(card);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const [conflict, setConflict] = useState(false);
  const [saved, setSaved] = useState(false);
  const imageUrl = draft.image_url?.trim() ?? "";
  const imageValid = imageUrl.length <= imageLimit && validImageUrl(imageUrl, approvedImageChannels);
  const title = draft.title.trim();
  const description = draft.description.trim();
  const changed = title !== original.title || description !== original.description || imageUrl !== (original.image_url ?? "");

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (pending || !title || !imageValid || !changed || conflict) return;
    setPending(true);
    setSaved(false);
    setError("");
    try {
      const result = await jsonMutation<{ card: KnowledgeCard }>(
        `${endpoint}/${encodeURIComponent(channel.channel_id)}/${encodeURIComponent(card.id)}`, "PUT", {
          title, description, image_url: imageUrl || null, expected_version: original.version,
        },
      );
      setOriginal(result.card);
      setDraft(result.card);
      setSaved(true);
      onSaved(channel.channel_id, result.card);
    } catch (requestError) {
      const stale = requestError instanceof ApiError && requestError.status === 409;
      setConflict(stale);
      setError(stale ? "Карточку уже изменили. Загрузите свежую версию перед сохранением." : getErrorMessage(requestError));
    } finally {
      setPending(false);
    }
  }

  async function reloadCard() {
    setPending(true);
    try {
      const fresh = await apiRequest<KnowledgeCatalog>(endpoint);
      const updated = fresh.channels.find((item) => item.channel_id === channel.channel_id)?.cards.find((item) => item.id === card.id);
      if (!updated) throw new Error("Карточка больше не доступна.");
      setOriginal(updated);
      setDraft(updated);
      setConflict(false);
      setError("");
      onSaved(channel.channel_id, updated);
    } catch (requestError) {
      setError(getErrorMessage(requestError));
    } finally {
      setPending(false);
    }
  }

  return (
    <div className="knowledge-editor">
      <form className="panel stack-form knowledge-form" onSubmit={(event) => void submit(event)}>
        <h2>{original.version === 0 ? "Новая карточка" : "Редактирование"}</h2>
        <label><span>Заголовок</span><input type="text" required maxLength={titleLimit} value={draft.title} disabled={pending}
          onChange={(event) => { setDraft({ ...draft, title: event.currentTarget.value }); setSaved(false); }} /></label>
        <label><span>Текст</span><textarea rows={6} maxLength={descriptionLimit} value={draft.description} disabled={pending}
          onChange={(event) => { setDraft({ ...draft, description: event.currentTarget.value }); setSaved(false); }} /></label>
        <label><span>Ссылка на изображение</span><input type="url" inputMode="url" placeholder="https://cdn.discordapp.com/attachments/…"
          maxLength={imageLimit} value={draft.image_url ?? ""} disabled={pending} aria-invalid={!imageValid} aria-describedby="knowledge-image-help"
          onChange={(event) => { setDraft({ ...draft, image_url: event.currentTarget.value }); setSaved(false); }} /></label>
        <small id="knowledge-image-help">{imageValid ? "Оставьте ссылку на иллюстрацию или очистите поле, чтобы убрать её." : "Проверьте ссылку на иллюстрацию из базы знаний."}</small>
        {error ? <Notice tone="error">{error}</Notice> : null}
        {saved ? <Notice tone="success">Изменения сохранены. Бот обновит карточку в Discord.</Notice> : null}
        <div className="knowledge-actions">
          {conflict && <Button variant="secondary" type="button" onClick={() => void reloadCard()} disabled={pending}>Загрузить свежую версию</Button>}
          <Button type="submit" disabled={pending || conflict || !changed || !title || !imageValid}>{pending && !conflict ? "Сохраняем…" : "Сохранить карточку"}</Button>
        </div>
      </form>
      <section className="panel knowledge-preview" aria-label="Предпросмотр карточки Discord">
        <h2>Предпросмотр</h2>
        <div className="knowledge-preview__card">
          <h3>{title || "Заголовок карточки"}</h3>
          {description ? <p>{description}</p> : null}
          {imageUrl && imageValid ? <ImagePreview key={imageUrl} src={imageUrl} alt="Изображение карточки"
            referrerPolicy="no-referrer" fallback={<p className="knowledge-preview__error">Изображение не загрузилось. Проверьте ссылку.</p>} /> : null}
        </div>
      </section>
    </div>
  );
}
