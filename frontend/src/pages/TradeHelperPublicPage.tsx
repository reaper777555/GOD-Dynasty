import { ErrorState, LoadingState, Notice } from "../components/ui";
import { useResource } from "../hooks";
import "./tradehelper-public.css";

const releasePath = "/api/public/tradehelper";
const releaseSizeFormat = new Intl.NumberFormat("ru-RU", { maximumFractionDigits: 1 });

type PublicTradeHelperRelease = {
  available: false;
} | {
  available: true;
  version: string;
  size_bytes: number;
};

export function TradeHelperPublicPage() {
  const release = useResource<PublicTradeHelperRelease>(releasePath);
  const installer = release.data?.available ? release.data : null;

  return <div className="public-page tradehelper-public">
    <header className="public-page__header">
      <h1>TradeHelper</h1>
      <p>Поиск по рынку, история цен и журнал сделок Majestic RP.</p>
    </header>
    <section className="tradehelper-public__download" aria-labelledby="tradehelper-installer-title">
      <div>
        <h2 id="tradehelper-installer-title">Установщик для Windows</h2>
        {installer ? <p>Версия {installer.version} · Windows x64 · {releaseSizeFormat.format(installer.size_bytes / 1024 ** 2)} МБ</p> : null}
        {release.loading && !installer ? <LoadingState label="Проверяем установщик" /> : null}
        {release.error ? <ErrorState message="Не удалось проверить доступность установщика." onRetry={() => void release.reload()} /> : null}
        {release.data && !release.data.available && !release.error
          ? <Notice tone="warning">Установщик временно недоступен.</Notice> : null}
      </div>
      {installer && !release.error ? <a className="button button--primary" href={`${releasePath}/download`}>
        Скачать TradeHelper
      </a> : null}
    </section>
    {installer && !release.error ? <section className="tradehelper-public__steps" aria-labelledby="tradehelper-license-title">
      <h2 id="tradehelper-license-title">Как получить лицензию</h2>
      <ol>
        <li>Установите TradeHelper и нажмите в приложении «Подключить через GOD».</li>
        <li>Войдите через Discord в открывшейся вкладке. Сверьте код на сайте с кодом в приложении и подтвердите подключение.</li>
        <li>Оставьте приложение открытым. Оно получит лицензию после одобрения заявки техподдержкой.</li>
      </ol>
      <p>Вступать в семью GOD Dynasty для заявки не нужно.</p>
    </section> : null}
  </div>;
}
