import { useRef, useState, type FormEvent } from "react";
import { ApiError, apiRequest } from "../api/client";
import { useAuth } from "../auth";
import { Button, EmptyState, ErrorState, LoadingState, Notice, PageTitle, StatusMark } from "../components/ui";
import { useResource } from "../hooks";
import { formatDate } from "../lib";
import { licensesPath, TradeHelperLicenseManagement } from "./TradeHelperLicenseManagement";
import { TradeHelperPairingQueue } from "./TradeHelperPairingQueue";
import "./support.css";
import "./staff-tradehelper.css";

type TradeHelperLicense = { license_id: string; activation_key: string; expires_at: string };
type LicenseHistoryItem = {
  license_id: string;
  created_at: string;
  expires_at: string;
  status: string;
  activated_at: string | null;
  last_validated_at: string | null;
  duration_days: number;
  actor_id: string;
};
type LicenseHistoryPage = { items: LicenseHistoryItem[]; next_offset: number | null };
type PilotInstaller = { available: false } | {
  available: true; version: string; platform: string; size_bytes: number; sha256: string;
};
const pilotPath = "/api/staff/tradehelper/pilot";

function TradeHelperPilotDownload() {
  const pilot = useResource<PilotInstaller>(pilotPath, undefined, { live: false });
  const installer = pilot.data;
  if (pilot.error || installer?.available !== true || installer.platform !== "Windows x64"
      || !/^[0-9]{1,3}\.[0-9]{1,3}\.[0-9]{1,3}(?:-r[1-9][0-9]{0,3})?$/.test(installer.version)
      || !Number.isSafeInteger(installer.size_bytes) || installer.size_bytes <= 0
      || !/^[a-f0-9]{64}$/.test(installer.sha256)) return null;
  const size = (installer.size_bytes / (1024 * 1024)).toLocaleString("ru-RU", { maximumFractionDigits: 1 });

  return <section className="support-panel" aria-labelledby="tradehelper-pilot-title">
    <header className="support-panel__head"><h2 id="tradehelper-pilot-title">Пилот TradeHelper</h2></header>
    <div className="tradehelper-pilot">
      <p>Версия {installer.version} · Windows x64 · EXE · {size} МБ</p>
      <a className="button button--primary" href={`${pilotPath}/download`}>Скачать пилот</a>
    </div>
  </section>;
}

function TradeHelperLicenseForm({ onIssued }: { onIssued: () => void }) {
  const retry = useRef<{ fingerprint: string; requestId: string } | null>(null);
  const sending = useRef(false);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [license, setLicense] = useState<TradeHelperLicense | null>(null);
  const [copyStatus, setCopyStatus] = useState<string | null>(null);

  function clearResult() {
    setLicense(null);
    setCopyStatus(null);
    setError(null);
  }

  async function issue(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (sending.current || license) return;
    const data = new FormData(event.currentTarget);
    const deviceId = String(data.get("device_id") ?? "").trim().toLowerCase();
    const durationDays = Number(data.get("duration_days"));
    if (!/^[a-f0-9]{64}$/.test(deviceId) || !Number.isSafeInteger(durationDays) || durationDays < 1) {
      setError("Укажите код устройства из 64 шестнадцатеричных символов и срок в целых днях.");
      return;
    }

    const fingerprint = `${deviceId}:${durationDays}`;
    if (retry.current?.fingerprint !== fingerprint) retry.current = { fingerprint, requestId: crypto.randomUUID() };
    const requestId = retry.current.requestId;
    sending.current = true;
    setPending(true);
    setError(null);
    try {
      const result = await apiRequest<TradeHelperLicense>(licensesPath, {
        method: "POST",
        body: JSON.stringify({ device_id: deviceId, duration_days: durationDays, request_id: requestId }),
        headers: { "Idempotency-Key": requestId },
      });
      if (!result?.license_id || !result.activation_key || !result.expires_at) throw new Error("Invalid license response");
      setLicense(result);
      onIssued();
    } catch (failure) {
      const denied = failure instanceof ApiError && (failure.status === 401 || failure.status === 403);
      setError(denied ? "Проверьте вход и право на выдачу лицензий."
        : "Не удалось выдать лицензию. Проверьте данные или повторите запрос.");
    } finally {
      sending.current = false;
      setPending(false);
    }
  }

  async function copyKey(key: string) {
    try {
      await navigator.clipboard.writeText(key);
      setCopyStatus("Ключ скопирован.");
    } catch {
      setCopyStatus("Выделите и скопируйте ключ вручную.");
    }
  }

  return <details className="support-panel support-tradehelper">
    <summary className="support-panel__head"><strong>Ручная выдача для старой версии</strong></summary>
    <form className="support-form" onSubmit={issue} onChange={clearResult}>
      <div className="support-tradehelper__fields">
        <label className="support-field">Код устройства
          <input name="device_id" autoComplete="off" autoCapitalize="none" spellCheck={false}
            minLength={64} maxLength={64} pattern="[a-fA-F0-9]{64}" placeholder="64 шестнадцатеричных символа" required disabled={pending} />
        </label>
        <label className="support-field">Срок, дней
          <input name="duration_days" type="number" min={1} step={1} defaultValue={30} required disabled={pending} />
        </label>
        <div className="support-actions">
          <Button type="submit" disabled={pending || Boolean(license)}>{pending ? "Выдаём…" : "Выдать лицензию"}</Button>
        </div>
      </div>
      {error ? <Notice tone="error">{error}</Notice> : null}
      {license ? <div className="support-tradehelper__result">
        <p role="status">Лицензия выдана до <time dateTime={license.expires_at}>{formatDate(license.expires_at, true)}</time>.</p>
        <p>Ключ активации <code>{license.activation_key}</code></p>
        <div className="support-actions">
          <Button type="button" variant="secondary" onClick={() => void copyKey(license.activation_key)}>Скопировать ключ</Button>
          {copyStatus ? <span role="status">{copyStatus}</span> : null}
        </div>
      </div> : null}
    </form>
  </details>;
}

function LicenseTime({ value }: { value: string | null }) {
  return value ? <time dateTime={value}>{formatDate(value, true)}</time> : <>—</>;
}

function LicenseStatus({ license }: { license: LicenseHistoryItem }) {
  if (license.status === "revoked") return <StatusMark label="Неактивна" />;
  if (license.status !== "active") return <StatusMark label="Статус неизвестен" />;
  if (Date.parse(license.expires_at) <= Date.now()) return <StatusMark label="Срок истёк" />;
  if (!license.activated_at) return <StatusMark label="Ожидает активации" tone="warning" />;
  return <StatusMark label="Активна" tone="success" />;
}

function TradeHelperLicenseHistory() {
  const [offsets, setOffsets] = useState([0]);
  const offset = offsets.at(-1) ?? 0;
  const history = useResource<LicenseHistoryPage>(`${licensesPath}?limit=20&offset=${offset}`);
  const next = history.data?.next_offset;
  const hasNext = typeof next === "number" && Number.isSafeInteger(next) && next > offset;

  return <section className="support-panel tradehelper-history" aria-labelledby="tradehelper-history-title">
    <header className="support-panel__head"><h2 id="tradehelper-history-title">История выдачи</h2></header>
    {history.error ? <ErrorState message={history.error} onRetry={() => void history.reload()} /> : null}
    {history.data?.items.length ? <ul className="tradehelper-history__list">
          {history.data.items.map(license => <li className="tradehelper-history__entry" key={license.license_id}>
            <div className="tradehelper-history__identity">
              <code>{license.license_id}</code>
              <LicenseStatus license={license} />
            </div>
            <dl className="tradehelper-history__facts">
              <div><dt>Выдана</dt><dd><LicenseTime value={license.created_at} /></dd></div>
              <div><dt>Срок при выдаче</dt><dd>{license.duration_days} дн.</dd></div>
              <div><dt>Действует до</dt><dd><LicenseTime value={license.expires_at} /></dd></div>
              <div><dt>Активирована</dt><dd><LicenseTime value={license.activated_at} /></dd></div>
              <div><dt>Последняя проверка</dt><dd><LicenseTime value={license.last_validated_at} /></dd></div>
              <div><dt>Выдал</dt><dd>{license.actor_id}</dd></div>
            </dl>
            <TradeHelperLicenseManagement licenseId={license.license_id} onRenewed={() => void history.reload()} />
          </li>)}
        </ul> : history.loading ? <LoadingState label="Загружаем историю лицензий" />
          : !history.error ? <EmptyState title="История пуста">Здесь появятся выданные в кабинете лицензии.</EmptyState> : null}
    {!history.error && (offsets.length > 1 || hasNext) ? <div className="support-actions support-pagination">
      <span>Страница {offsets.length}</span>
      <Button type="button" variant="secondary" disabled={history.loading || offsets.length === 1}
        onClick={() => setOffsets(previous => previous.slice(0, -1))}>Назад</Button>
      <Button type="button" variant="secondary" disabled={history.loading || !hasNext}
        onClick={() => { if (hasNext) setOffsets(previous => [...previous, next]); }}>Далее</Button>
    </div> : null}
  </section>;
}

export function StaffTradeHelperPage() {
  const { me } = useAuth();
  const [historyRevision, setHistoryRevision] = useState(0);
  if (me?.permissions.tradehelper_license_issuer !== true) {
    return <section className="panel">
      <h1>Недостаточно прав</h1>
      <p>Раздел TradeHelper доступен только техподдержке GOD Dynasty.</p>
    </section>;
  }

  return <div className="support-page">
    <PageTitle title="Лицензии TradeHelper" />
    <TradeHelperPairingQueue onApproved={() => setHistoryRevision(revision => revision + 1)} />
    <TradeHelperLicenseHistory key={historyRevision} />
    <TradeHelperPilotDownload />
    <TradeHelperLicenseForm onIssued={() => setHistoryRevision(revision => revision + 1)} />
  </div>;
}
