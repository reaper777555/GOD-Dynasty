import { useLayoutEffect, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { createPortal } from "react-dom";
import { Icon } from "./icons";
import "./image-preview.css";

interface ImagePreviewProps {
  src: string;
  alt: string;
  fallback: ReactNode;
  referrerPolicy?: ComponentProps<"img">["referrerPolicy"];
}

export function ImagePreview({ src, alt, fallback, referrerPolicy }: ImagePreviewProps) {
  const dialog = useRef<HTMLDialogElement>(null);
  const closeButton = useRef<HTMLButtonElement>(null);
  const viewport = useRef<HTMLDivElement>(null);
  const [thumbnailFailed, setThumbnailFailed] = useState(false);
  const [viewing, setViewing] = useState(false);
  const [zoomed, setZoomed] = useState(false);
  const [imageFailed, setImageFailed] = useState(false);

  useLayoutEffect(() => {
    const stage = viewport.current;
    if (zoomed && stage) {
      stage.scrollLeft = (stage.scrollWidth - stage.clientWidth) / 2;
      stage.scrollTop = (stage.scrollHeight - stage.clientHeight) / 2;
    }
  }, [zoomed]);

  if (thumbnailFailed) return fallback;

  return (
    <>
      <button type="button" className="image-preview-trigger" aria-haspopup="dialog"
        aria-label={`Открыть изображение «${alt}»`} onClick={(event) => {
          event.currentTarget.focus({ preventScroll: true });
          dialog.current?.showModal();
          closeButton.current?.focus({ preventScroll: true });
          setViewing(true);
        }}>
        <img src={src} alt={alt} loading="lazy" decoding="async" referrerPolicy={referrerPolicy}
          onError={() => setThumbnailFailed(true)} />
        <span className="image-preview-trigger__hint" aria-hidden="true">
          <Icon name="arrow" width="18" height="18" />
        </span>
      </button>
      {createPortal(
        <dialog ref={dialog} className="image-preview-dialog" aria-label={alt}
          onClick={(event) => {
            if (event.target === event.currentTarget) event.currentTarget.close();
          }}
          onClose={() => {
            if (dialog.current?.open) return;
            setViewing(false);
            setZoomed(false);
            setImageFailed(false);
          }}>
          <div className="image-preview-dialog__panel">
            <header className="image-preview-dialog__header">
              <strong className="image-preview-dialog__title">{alt}</strong>
              <button type="button" className="image-preview-dialog__control" disabled={imageFailed}
                aria-pressed={zoomed} onClick={() => setZoomed(!zoomed)}>
                {zoomed ? "Уместить" : "Увеличить"}
              </button>
              <button type="button" ref={closeButton} className="image-preview-dialog__control"
                aria-label="Закрыть просмотр" onClick={() => dialog.current?.close()}>
                <Icon name="close" width="20" height="20" />
              </button>
            </header>
            {viewing ? <div ref={viewport} className="image-preview-dialog__stage" data-zoomed={zoomed}
              tabIndex={zoomed ? 0 : undefined} aria-label={zoomed ? "Увеличенное изображение" : undefined}>
              {imageFailed ? <p role="status">Не удалось загрузить изображение.</p> : (
                <div className="image-preview-dialog__canvas">
                  <img src={src} alt={alt} draggable={false} decoding="async" referrerPolicy={referrerPolicy}
                    onError={() => setImageFailed(true)} />
                </div>
              )}
            </div> : null}
          </div>
        </dialog>,
        document.body,
      )}
    </>
  );
}
