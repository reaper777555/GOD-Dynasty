export function MajesticUpdateHint({ loginRequired, canRecover }: {
  loginRequired?: boolean;
  canRecover?: boolean;
}) {
  if (!loginRequired) return <>Сборщик повторяет попытки автоматически. Можно подождать.</>;
  return <>Majestic ID запросил повторный вход владельца.{" "}
    {canRecover ? <a href="/staff/majestic-recovery">Открыть восстановление</a> : null}
  </>;
}
