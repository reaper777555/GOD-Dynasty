/* GOD Marketplace integration of the GOD Screenshot Studio. Images stay in this browser. */
import core from './studio-core.js';


  var MAX_BYTES = 1500000;
  var TARGET_BYTES = 1400000;
  var MAX_INPUT_BYTES = 100000000;
  var THUMB_MAX_BYTES = 16000000;
  var MAX_RASTER_LAYERS = 6;
  var MAX_RASTER_FILE_BYTES = 12000000;
  var MAX_RASTER_TOTAL_BYTES = 24000000;
  var MAX_RASTER_TOTAL_PIXELS = 24000000;
  var ALLOWED_TYPES = new Set(['image/png', 'image/jpeg', 'image/webp']);
  var PRESETS = [
    ['original', 'Без фильтра'],
    ['enhance', 'Улучшить'],
    ['vivid', 'Ярче'],
    ['warm', 'Теплее'],
    ['cool', 'Холоднее'],
    ['soft', 'Мягче'],
    ['monochrome', 'Ч/б']
  ];
  var nextId = 1;

  function escapeHtml(value) {
    return String(value == null ? '' : value).replace(/[&<>"']/g, function (character) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[character];
    });
  }

  function sizeLabel(bytes) {
    if (!Number.isFinite(bytes)) return '—';
    if (bytes < 1000) return Math.round(bytes) + ' Б';
    if (bytes < 1000000) return (bytes / 1000).toLocaleString('ru-RU', { maximumFractionDigits: 1 }) + ' КБ';
    return (bytes / 1000000).toLocaleString('ru-RU', { maximumFractionDigits: 2 }) + ' МБ';
  }

  function cleanName(name) {
    var base = String(name || 'screenshot').replace(/[\\/\u0000-\u001f<>:"|?*]/g, '_').replace(/^\.+/, '').trim();
    return base || 'screenshot';
  }

  function outputExtension(mime) {
    return mime === 'image/png' ? '.png' : mime === 'image/jpeg' ? '.jpg' : '.webp';
  }

  function outputName(item, used) {
    var source = cleanName(item.file.name).replace(/\.[^.]+$/, '') || 'screenshot';
    var ext = outputExtension(item.result.mimeType || item.result.blob.type);
    var stem = source + '-god';
    var name = stem + ext;
    var index = 2;
    while (used.has(name.toLocaleLowerCase('ru-RU'))) name = stem + '-' + index++ + ext;
    used.add(name.toLocaleLowerCase('ru-RU'));
    return name;
  }

  function defaultOptions() {
    return { preset: 'original', brightness: 0, contrast: 0, saturation: 0, smoothing: 0, rotation: 0, crop: null, annotations: [], rasterLayers: [], outputFormat: 'auto' };
  }

  function copyOptions(options) {
    return Object.assign({}, options, {
      crop: options.crop ? Object.assign({}, options.crop) : null,
      annotations: (options.annotations || []).map(function (entry) {
        return Object.assign({}, entry, {
          points: entry.points.map(function (point) { return Object.assign({}, point); }),
          source: entry.source ? Object.assign({}, entry.source) : null
        });
      }),
      rasterLayers: (options.rasterLayers || []).map(function (entry) { return Object.assign({}, entry); })
    });
  }

  function messageForError(error) {
    var code = error && error.code;
    if (code === 'UNSUPPORTED_FORMAT') return 'Поддерживаются PNG, JPEG и WebP. Для GIF, AVIF, BMP и SVG нужен другой исходник.';
    if (code === 'ANIMATED_UNSUPPORTED') return 'Анимированный WebP не подходит. Выберите статичный скриншот.';
    if (code === 'IMAGE_TOO_LARGE') return 'Изображение слишком велико для безопасной обработки: до 100 МБ, 48 Мп и 16 384 пикселей по стороне.';
    if (code === 'SMOOTHING_TOO_LARGE') return 'Сглаживание доступно до 12 Мп. Выключите его для этого изображения.';
    if (code === 'RETOUCH_TOO_LARGE') return 'Кисть сглаживания доступна до 12 Мп. Выберите исходник меньшего размера.';
    if (code === 'RETOUCH_UNSUPPORTED') return 'В этом браузере кисть сглаживания недоступна. Остальные инструменты работают; попробуйте современный Chrome или Edge.';
    if (code === 'CLONE_TOO_LARGE') return 'Штамп доступен для изображений до 4 Мп. Уменьшите исходник или используйте другие инструменты.';
    if (code === 'CLONE_LIMIT') return 'Не более 24 мазков штампа на одно фото. Удалите ненужные мазки.';
    if (code === 'CLONE_UNSUPPORTED') return 'Штамп недоступен в этом браузере. Попробуйте современный Chrome или Edge.';
    if (code === 'RASTER_LIMIT') return 'Слой не добавлен: до 6 изображений, 12 МБ и 8 Мп на файл; вместе — до 24 МБ и 24 Мп.';
    if (code === 'TRANSPARENCY_UNSUPPORTED') return 'JPEG не сохраняет прозрачность. Выберите «Авто», WebP или PNG.';
    if (code === 'LIMIT_UNREACHABLE' || code === 'SIZE_LIMIT_UNREACHABLE') return 'Не удалось уложить это изображение в 1,5 МБ. Попробуйте другой выходной формат.';
    if (code === 'DECODE_FAILED' || code === 'INVALID_IMAGE') return 'Не удалось прочитать изображение. Попробуйте другой файл.';
    if (code === 'INVALID_FILE') return 'Файл пустой или повреждён. Выберите другой скриншот.';
    if (code === 'FORMAT_UNSUPPORTED' || code === 'FILTER_UNSUPPORTED' || code === 'UNSUPPORTED_BROWSER') return 'Этот браузер не поддерживает выбранный формат или фильтр. Попробуйте «Авто» либо другой браузер.';
    if (code === 'ABORTED' || (error && error.name === 'AbortError')) return 'Обработка остановлена.';
    return 'Не удалось обработать изображение. Повторите попытку или выберите другой формат.';
  }

  function stageLabel(stage) {
    return { decode: 'Чтение', filter: 'Фильтр', encode: 'Сжатие', done: 'Готово' }[stage] || 'Обработка';
  }

  function isSupportedFile(file) {
    return !!(file && (ALLOWED_TYPES.has(String(file.type || '').toLowerCase()) || /\.(?:png|jpe?g|webp)$/i.test(file.name)));
  }
  function isEligibleFile(file) { return !!(isSupportedFile(file) && file.size > 0 && file.size <= MAX_INPUT_BYTES); }

  function triggerDownload(blob, filename) {
    var url = URL.createObjectURL(blob);
    var anchor = document.createElement('a');
    anchor.href = url;
    anchor.download = filename;
    anchor.style.display = 'none';
    document.body.appendChild(anchor);
    anchor.click();
    anchor.remove();
    window.setTimeout(function () { URL.revokeObjectURL(url); }, 60000);
  }

  var crcTable = (function () {
    var table = new Uint32Array(256);
    for (var i = 0; i < 256; i++) {
      var value = i;
      for (var bit = 0; bit < 8; bit++) value = (value & 1) ? 0xedb88320 ^ (value >>> 1) : value >>> 1;
      table[i] = value >>> 0;
    }
    return table;
  }());

  async function blobCrc32(blob) {
    var crc = 0xffffffff;
    if (typeof blob.stream === 'function') {
      var reader = blob.stream().getReader();
      try {
        while (true) {
          var read = await reader.read();
          if (read.done) break;
          var bytes = read.value;
          for (var i = 0; i < bytes.length; i++) crc = crcTable[(crc ^ bytes[i]) & 255] ^ (crc >>> 8);
        }
      } finally { reader.releaseLock(); }
    } else {
      var buffer = new Uint8Array(await blob.arrayBuffer());
      for (var j = 0; j < buffer.length; j++) crc = crcTable[(crc ^ buffer[j]) & 255] ^ (crc >>> 8);
    }
    return (crc ^ 0xffffffff) >>> 0;
  }

  function dosTime(date) {
    return ((date.getHours() & 31) << 11) | ((date.getMinutes() & 63) << 5) | ((Math.floor(date.getSeconds() / 2)) & 31);
  }

  function dosDate(date) {
    var year = Math.max(1980, Math.min(2107, date.getFullYear()));
    return ((year - 1980) << 9) | (((date.getMonth() + 1) & 15) << 5) | (date.getDate() & 31);
  }

  async function createZip(entries, onProgress) {
    if (!Array.isArray(entries) || !entries.length) throw new Error('ZIP_EMPTY');
    if (entries.length > 65535) throw new Error('ZIP_TOO_MANY_FILES');
    var encoder = new TextEncoder();
    var localParts = [];
    var centralParts = [];
    var offset = 0;
    var centralLength = 0;
    var now = new Date();
    for (var index = 0; index < entries.length; index++) {
      var entry = entries[index];
      if (!(entry.blob instanceof Blob)) throw new Error('ZIP_INVALID_BLOB');
      var name = cleanName(entry.name);
      var nameBytes = encoder.encode(name);
      var bytes = entry.blob.size;
      if (nameBytes.length > 65535 || bytes >= 0x100000000 || offset + bytes + nameBytes.length + 30 >= 0x100000000) {
        throw new Error('ZIP_SIZE_LIMIT');
      }
      var crc = await blobCrc32(entry.blob);
      var local = new Uint8Array(30 + nameBytes.length);
      var l = new DataView(local.buffer);
      l.setUint32(0, 0x04034b50, true);
      l.setUint16(4, 20, true);
      l.setUint16(6, 0x0800, true); // UTF-8 file name
      l.setUint16(8, 0, true); // Store: images are already compressed
      l.setUint16(10, dosTime(now), true);
      l.setUint16(12, dosDate(now), true);
      l.setUint32(14, crc, true);
      l.setUint32(18, bytes, true);
      l.setUint32(22, bytes, true);
      l.setUint16(26, nameBytes.length, true);
      l.setUint16(28, 0, true);
      local.set(nameBytes, 30);
      localParts.push(local, entry.blob);

      var central = new Uint8Array(46 + nameBytes.length);
      var c = new DataView(central.buffer);
      c.setUint32(0, 0x02014b50, true);
      c.setUint16(4, 20, true);
      c.setUint16(6, 20, true);
      c.setUint16(8, 0x0800, true);
      c.setUint16(10, 0, true);
      c.setUint16(12, dosTime(now), true);
      c.setUint16(14, dosDate(now), true);
      c.setUint32(16, crc, true);
      c.setUint32(20, bytes, true);
      c.setUint32(24, bytes, true);
      c.setUint16(28, nameBytes.length, true);
      c.setUint16(30, 0, true);
      c.setUint16(32, 0, true);
      c.setUint16(34, 0, true);
      c.setUint16(36, 0, true);
      c.setUint32(38, 0, true);
      c.setUint32(42, offset, true);
      central.set(nameBytes, 46);
      centralParts.push(central);
      offset += local.length + bytes;
      centralLength += central.length;
      if (onProgress) onProgress(index + 1, entries.length);
    }
    if (offset + centralLength >= 0x100000000) throw new Error('ZIP_SIZE_LIMIT');
    var end = new Uint8Array(22);
    var e = new DataView(end.buffer);
    e.setUint32(0, 0x06054b50, true);
    e.setUint16(4, 0, true);
    e.setUint16(6, 0, true);
    e.setUint16(8, entries.length, true);
    e.setUint16(10, entries.length, true);
    e.setUint32(12, centralLength, true);
    e.setUint32(16, offset, true);
    e.setUint16(20, 0, true);
    return new Blob(localParts.concat(centralParts, [end]), { type: 'application/zip' });
  }

  export function mountStudio(root) {
    if (!root || root.dataset.mssMounted === '1') return null;
    root.dataset.mssMounted = '1';
    if (!core || typeof core.processImageFile !== 'function') {
      root.innerHTML = '<section class="mss-fatal" role="alert"><h1>Скриншоты</h1><p>Модуль обработки не загрузился. Обновите страницу; файлы никуда не отправлялись.</p></section>';
      return null;
    }

    var items = [];
    var selectedId = null;
    var running = false;
    var stopRequested = false;
    var zipBusy = false;
    var workspaceOpen = false;
    var queueOpen = false;
    var settingsOpen = false;
    var activePointerId = null;
    var cancelActivePointer = null;
    var touchPoints = new Map();
    var pinchGesture = null;
    var zoomPercent = 100;
    var panX = 0;
    var panY = 0;
    var splitPercent = 0;
    var activeTool = 'hand';
    var drawColor = '#a78bfa';
    var drawSize = 8;
    var drawOpacity = 100;
    var selectedLayerIndex = -1;
    var selectedRasterId = null;
    var nextLayerId = 1;
    var rasterAddsInFlight = new WeakSet();
    var retouchSize = 28;
    var retouchStrength = 2;
    var cloneSize = 28;
    var clonePickMode = false;
    var CLONE_SOURCE_LIMIT_PIXELS = 4000000;
    var CLONE_SOURCE_LIMIT_TEXT = 'Исходник больше 4 Мп: штамп здесь недоступен. Остальные инструменты работают.';
    var clonePreviewCache = {};
    var cloneRetouchPreviewCache = {};
    var drawText = '';
    var spaceHeld = false;
    var thumbnailChain = Promise.resolve();
    var toastTimer = null;
    var canRetouch = typeof core.supportsSelectiveSmoothing === 'function' && core.supportsSelectiveSmoothing();
    var retouchPreviewCache = {};
    var retouchPreviewFrame = 0;
    var RETOUCH_SOURCE_LIMIT_PIXELS = 12000000;
    var RETOUCH_SOURCE_LIMIT_TEXT = 'Исходник больше 12 Мп: этой кистью рисовать нельзя. Обработать без неё можно.';
    root.innerHTML = [
      '<section class="mss-page is-empty" aria-labelledby="mss-title">',
      '  <header class="mss-header"><div class="mss-heading"><h1 id="mss-title">Подготовка скриншотов для Majestic Marketplace</h1><p>Файлы остаются в браузере</p></div><div class="mss-header-actions"><button class="mss-button mss-button-secondary mss-header-add" data-mss-add type="button" hidden>Добавить файлы</button><button class="mss-button mss-button-secondary mss-expand" data-mss-expand type="button" hidden aria-label="Развернуть рабочую область">Развернуть</button></div></header>',
      '  <div class="mss-drop" data-mss-drop role="button" tabindex="0" aria-label="Выбрать изображения. Нажмите Enter или пробел, чтобы выбрать файлы"><span class="mss-drop-icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none"><path d="M12 16V4m0 0L7.5 8.5M12 4l4.5 4.5M4 16.5v2.25C4 20 5 21 6.25 21h11.5C19 21 20 20 20 18.75V16.5" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"/></svg></span><strong>Выбрать изображения</strong><span>PNG, JPEG или WebP · несколько файлов сразу · перетащите или вставьте Ctrl+V</span></div>',
      '  <input class="mss-file-input" data-mss-file type="file" accept="image/png,image/jpeg,image/webp" multiple tabindex="-1" aria-hidden="true">',
      '  <div class="mss-workspace">',
      '    <section class="mss-queue" aria-labelledby="mss-queue-title"><div class="mss-panel-head"><div><h2 id="mss-queue-title">Файлы <span data-mss-count>0</span></h2><p>Выберите файл для настройки</p></div><button class="mss-text-button" data-mss-clear type="button">Очистить</button></div><div class="mss-list" data-mss-list></div><button class="mss-queue-add" data-mss-add type="button">+ Добавить файлы</button></section>',
      '    <div class="mss-editor">',
      '      <section class="mss-preview-panel" aria-labelledby="mss-preview-title"><div class="mss-panel-head mss-preview-head"><div><h2 id="mss-preview-title" data-mss-preview-name>Предпросмотр</h2><p data-mss-preview-subtitle>Добавьте изображение, чтобы увидеть сравнение</p></div><div class="mss-canvas-actions"><button class="mss-canvas-button" data-mss-zoom-out type="button" aria-label="Уменьшить изображение">−</button><output data-mss-zoom-value>По размеру</output><button class="mss-canvas-button" data-mss-zoom-in type="button" aria-label="Увеличить изображение">+</button><button class="mss-canvas-button mss-fit-button" data-mss-zoom-fit type="button">Вписать</button><button class="mss-button mss-button-secondary mss-download-one" data-mss-download-one type="button" disabled>Скачать файл</button></div></div><div class="mss-preview-stage"><div class="mss-tool-rail" role="toolbar" aria-label="Инструменты изображения"><button type="button" data-mss-tool="hand" title="Рука · пробел" aria-label="Перемещать фото">✋<span>Рука</span></button><button type="button" data-mss-tool="stroke" title="Кисть" aria-label="Рисовать кистью">✎<span>Кисть</span></button><button type="button" data-mss-tool="erase" title="Удалить пометку" aria-label="Стереть пометку">◇<span>Ластик</span></button><button type="button" data-mss-tool="arrow" title="Стрелка" aria-label="Нарисовать стрелку">↗<span>Стрелка</span></button><button type="button" data-mss-tool="rect" title="Рамка" aria-label="Нарисовать рамку">□<span>Рамка</span></button><button type="button" data-mss-tool="redact" title="Закрыть область" aria-label="Закрыть область">▣<span>Закрыть</span></button><button type="button" data-mss-tool="text" title="Текст" aria-label="Добавить текст">T<span>Текст</span></button><button type="button" data-mss-crop title="Кадрировать" aria-label="Кадрировать" aria-pressed="false">⌗<span>Кадр</span></button></div><div data-mss-preview></div></div></section>',
      '      <section class="mss-controls" aria-labelledby="mss-controls-title"><div class="mss-panel-head"><div><h2 id="mss-controls-title">Настройки</h2><p>Фильтр для выбранного файла</p></div><div class="mss-undo-reset"><button class="mss-text-button" data-mss-undo type="button" title="Ctrl+Z">Отменить</button><button class="mss-text-button" data-mss-redo type="button" title="Ctrl+Shift+Z">Повторить</button><button class="mss-text-button" data-mss-reset type="button">Сбросить</button></div></div><div class="mss-draw-settings"><div class="mss-draw-settings-head"><strong data-mss-tool-name>Рука</strong><span data-mss-tool-tip>Перетаскивайте фото; колесо — масштаб.</span></div><label class="mss-draw-text" data-mss-draw-text-wrap hidden>Надпись <input data-mss-draw-text type="text" maxlength="80" placeholder="Напишите текст и нажмите на фото" aria-label="Текст пометки"></label><div class="mss-draw-fields"><label>Цвет <input data-mss-draw-color type="color" value="#a78bfa" aria-label="Цвет пометки"></label><label>Толщина <input data-mss-draw-size type="range" min="2" max="40" value="8" aria-label="Толщина пометки"><output data-mss-draw-size-value>8</output></label></div></div><div class="mss-preset-list" data-mss-presets role="group" aria-label="Готовые фильтры"></div><div class="mss-geometry"><button class="mss-tool-button" data-mss-rotate-left type="button" title="Повернуть на 90° влево">↶ Повернуть</button><button class="mss-tool-button" data-mss-rotate-right type="button" title="Повернуть на 90° вправо">Повернуть ↷</button><button class="mss-tool-button" data-mss-crop-clear type="button" hidden>Убрать кадр</button></div><p class="mss-crop-hint" data-mss-crop-hint hidden>Выделите область на изображении. Кадрирование применится при обработке.</p><details class="mss-adjustments" open><summary>Точная настройка <span>Яркость, контраст, насыщенность и формат</span></summary><div class="mss-adjustments-body"><div class="mss-sliders">',
      '        <label class="mss-slider-row"><span>Яркость</span><input type="range" data-mss-slider="brightness" min="-100" max="100" value="0"><output data-mss-value="brightness">0</output></label>',
      '        <label class="mss-slider-row"><span>Контраст</span><input type="range" data-mss-slider="contrast" min="-100" max="100" value="0"><output data-mss-value="contrast">0</output></label>',
      '        <label class="mss-slider-row"><span>Насыщенность</span><input type="range" data-mss-slider="saturation" min="-100" max="100" value="0"><output data-mss-value="saturation">0</output></label>',
      '        <label class="mss-slider-row"><span>Сглаживание</span><input type="range" data-mss-slider="smoothing" min="0" max="3" step="1" value="0"><output data-mss-value="smoothing">0</output></label>',
      '      </div><p class="mss-smoothing-note">Сглаживание выключено по умолчанию: оно может смягчить мелкий текст.</p><label class="mss-format"><span>Выходной формат</span><select data-mss-format><option value="auto">Авто</option><option value="webp">WebP</option><option value="jpeg">JPEG</option><option value="png">PNG</option></select></label></div></details><div class="mss-control-footer"><button class="mss-button mss-button-secondary" data-mss-apply-all type="button">Фильтр для всех</button><button class="mss-button mss-button-primary" data-mss-process-one type="button">Обработать файл</button></div><p class="mss-filter-note" data-mss-filter-note></p></section>',
      '    </div>',
      '  </div>',
      '  <div class="mss-actions"><div class="mss-summary" data-mss-summary aria-live="polite">Добавьте изображения для обработки.</div><div class="mss-action-buttons"><span class="mss-limit">До 1,5 МБ на файл</span><button class="mss-button mss-button-secondary" data-mss-stop type="button" hidden>Остановить</button><button class="mss-button mss-button-primary" data-mss-process-all type="button" disabled>Обработать всё</button><button class="mss-button mss-button-outline" data-mss-zip type="button" disabled>Скачать ZIP</button></div></div>',
      '  <p class="mss-toast" data-mss-toast role="status" aria-live="polite"></p>',
      '</section>'
    ].join('');

    var retouchButton = document.createElement('button');
    retouchButton.type = 'button';
    retouchButton.dataset.mssTool = 'retouch';
    retouchButton.title = 'Локально сгладить неровности';
    retouchButton.setAttribute('aria-label', 'Локально сгладить область');
    retouchButton.innerHTML = '<span>Сгладить</span>';
    if (!canRetouch) { retouchButton.disabled = true; retouchButton.title = 'Кисть недоступна: браузер не поддерживает Canvas-размытие'; }
    root.querySelector('[data-mss-tool="stroke"]').after(retouchButton);
    var cloneButton = document.createElement('button');
    cloneButton.type = 'button';
    cloneButton.dataset.mssTool = 'clone';
    cloneButton.title = 'Копировать пиксели с другого участка фото';
    cloneButton.setAttribute('aria-label', 'Ретушировать штампом');
    cloneButton.innerHTML = '<span>Штамп</span>';
    retouchButton.after(cloneButton);
    var selectTool = document.createElement('button');
    selectTool.type = 'button';
    selectTool.dataset.mssTool = 'select';
    selectTool.title = 'Выбрать и переместить пометку';
    selectTool.setAttribute('aria-label', 'Выбрать и переместить пометку');
    selectTool.innerHTML = '<span>Выбор</span>';
    root.querySelector('[data-mss-tool="hand"]').after(selectTool);
    var drawFields = root.querySelector('.mss-draw-fields');
    drawFields.querySelector('[data-mss-draw-color]').closest('label').setAttribute('data-mss-color-wrap', '');
    var strengthLabel = document.createElement('label');
    strengthLabel.setAttribute('data-mss-retouch-strength-wrap', '');
    strengthLabel.innerHTML = 'Сила <input data-mss-retouch-strength type="range" min="1" max="3" step="1" value="2" aria-label="Сила локального сглаживания"><output data-mss-retouch-strength-value>2</output>';
    drawFields.appendChild(strengthLabel);
    var opacityLabel = document.createElement('label');
    opacityLabel.setAttribute('data-mss-opacity-wrap', '');
    opacityLabel.innerHTML = 'Непрозрачность <input data-mss-draw-opacity type="range" min="10" max="100" step="5" value="100" aria-label="Непрозрачность кисти"><output data-mss-draw-opacity-value>100%</output>';
    drawFields.appendChild(opacityLabel);
    var cloneSourceWrap = document.createElement('div');
    cloneSourceWrap.className = 'mss-clone-source';
    cloneSourceWrap.setAttribute('data-mss-clone-source-wrap', '');
    cloneSourceWrap.hidden = true;
    cloneSourceWrap.innerHTML = '<button class="mss-button mss-button-secondary" data-mss-clone-pick type="button" aria-pressed="false">Выбрать источник</button><span data-mss-clone-source-value role="status">Источник не выбран</span><small>Коснитесь чистого участка, затем рисуйте по дефекту. Alt+клик — быстрый выбор источника.</small>';
    drawFields.after(cloneSourceWrap);
    var layersPanel = document.createElement('section');
    layersPanel.className = 'mss-layers';
    layersPanel.setAttribute('aria-label', 'Слои изображения и пометок');
    layersPanel.innerHTML = '<div class="mss-section-head"><strong>Слои</strong><span>Фото под пометками</span></div><button class="mss-raster-add" type="button" data-mss-add-raster>+ Добавить изображение</button><input data-mss-raster-input type="file" accept="image/png,image/jpeg,image/webp" hidden aria-label="Выбрать изображение для слоя"><div data-mss-layers></div>';
    root.querySelector('.mss-draw-settings').after(layersPanel);
    var filtersPanel = document.createElement('details');
    filtersPanel.className = 'mss-filters-panel';
    filtersPanel.innerHTML = '<summary>Фильтры и поворот <span>7 вариантов · поворот на 90°</span></summary>';
    layersPanel.after(filtersPanel);
    filtersPanel.appendChild(root.querySelector('.mss-preset-list'));
    filtersPanel.appendChild(root.querySelector('.mss-geometry'));
    root.querySelector('.mss-adjustments').removeAttribute('open');
    var header = root.querySelector('.mss-header');
    var brand = document.createElement('div');
    brand.className = 'mss-brand';
    brand.innerHTML = '<img class="mss-brand-mark" src="/community.svg" alt=""><span><strong>GOD</strong><small>STUDIO</small></span>';
    header.prepend(brand);
    root.querySelector('#mss-title').textContent = 'Редактор изображений';
    root.querySelector('.mss-heading p').textContent = 'Подготовка скриншотов для Majestic Marketplace · файлы остаются в браузере';
    var queueToggle = document.createElement('button');
    queueToggle.type = 'button';
    queueToggle.className = 'mss-button mss-button-secondary mss-queue-toggle';
    queueToggle.dataset.mssQueueToggle = '';
    queueToggle.setAttribute('aria-controls', 'mss-queue-panel');
    queueToggle.setAttribute('aria-expanded', 'false');
    queueToggle.textContent = 'Файлы';
    root.querySelector('.mss-header-actions').prepend(queueToggle);
    root.querySelector('.mss-queue').id = 'mss-queue-panel';
    var exportPanel = document.createElement('section');
    exportPanel.className = 'mss-export';
    exportPanel.innerHTML = '<div class="mss-section-head"><strong>Экспорт</strong><span>Для Marketplace · не более 1,5 МБ</span></div>';
    root.querySelector('.mss-controls').appendChild(exportPanel);
    exportPanel.appendChild(root.querySelector('.mss-format'));
    var exportHint = document.createElement('p');
    exportHint.className = 'mss-export-hint';
    exportHint.textContent = 'Обработайте файл, затем скачайте его или весь набор ZIP.';
    exportPanel.appendChild(exportHint);

    // A single compact disclosure keeps the canvas usable on narrow screens.
    // Desktop always shows the settings panel; the button is CSS-hidden there.
    var settingsHead = root.querySelector('.mss-controls .mss-panel-head');
    root.querySelector('.mss-controls').id = 'mss-controls-panel';
    var settingsToggle = document.createElement('button');
    settingsToggle.className = 'mss-settings-toggle';
    settingsToggle.type = 'button';
    settingsToggle.setAttribute('data-mss-settings-toggle', '');
    settingsToggle.setAttribute('aria-controls', 'mss-controls-panel');
    settingsHead.insertBefore(settingsToggle, settingsHead.querySelector('.mss-undo-reset'));

    // Browser-dependent emoji glyphs made the toolbar look different on each
    // device. Use one small outline icon family with visible labels on desktop.
    var toolPaths = {
      hand: '<path d="M8 12V6a1.5 1.5 0 0 1 3 0v5-7a1.5 1.5 0 0 1 3 0v7-5a1.5 1.5 0 0 1 3 0v6-3a1.5 1.5 0 0 1 3 0v6a7 7 0 0 1-7 7h-2a7 7 0 0 1-5.6-2.8L3 15.8a1.7 1.7 0 0 1 2.7-2.1L8 16"/>',
      select: '<path d="M5 3v17l4.5-4.5 3 5 2-1.2-3-5 6.2-.8L5 3Z"/>',
      stroke: '<path d="m5 19 3.5-.7L20 6.8 17.2 4 5.7 15.5 5 19Z"/><path d="m14.5 6.7 2.8 2.8"/>',
      retouch: '<path d="M5 17c2.8 2.8 5.6 2.8 8.4 0L20 10.4 13.6 4 7 10.6C4.2 13.4 4.2 15.3 5 17Z"/><path d="M4 21h16M7 14l3 3"/>',
      clone: '<circle cx="8" cy="7" r="2"/><path d="M8 11v3m-4 6h16M5 17c2-3 4-4 7-4s5 1 7 4"/>',
      erase: '<path d="m3 14 9.5-9.5a2 2 0 0 1 2.8 0l4.2 4.2a2 2 0 0 1 0 2.8L12 19H7l-4-4a1.4 1.4 0 0 1 0-1Z"/><path d="m8 10 7 7M12 19h9"/>',
      arrow: '<path d="M5 19 19 5M10 5h9v9"/>',
      rect: '<rect x="4" y="5" width="16" height="14" rx="1"/>',
      redact: '<rect x="4" y="5" width="16" height="14" rx="1"/><path d="M4 9h16M4 13h16M4 17h16"/>',
      text: '<path d="M4 6h16M12 6v13M9 19h6"/>',
      crop: '<path d="M7 3v14a2 2 0 0 0 2 2h12M3 7h14a2 2 0 0 1 2 2v12"/>'
    };
    root.querySelectorAll('.mss-tool-rail button').forEach(function (button) {
      var label = button.querySelector('span').textContent;
      var key = button.dataset.mssTool || 'crop';
      button.innerHTML = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">' + toolPaths[key] + '</svg><span>' + escapeHtml(label) + '</span>';
    });

    // On phones not every tool fits in one row. Keep native swipe scrolling,
    // but expose bounded button controls as a visible and keyboardable route.
    var toolRail = root.querySelector('.mss-tool-rail');
    toolRail.id = 'mss-tool-rail';
    var toolStrip = document.createElement('div');
    toolStrip.className = 'mss-tools-strip';
    var toolPrev = document.createElement('button');
    var toolNext = document.createElement('button');
    [toolPrev, toolNext].forEach(function (button, index) {
      button.className = 'mss-tools-scroll';
      button.type = 'button';
      button.setAttribute(index ? 'data-mss-tools-next' : 'data-mss-tools-prev', '');
      button.setAttribute('aria-controls', 'mss-tool-rail');
      button.setAttribute('aria-label', index ? 'Следующие инструменты' : 'Предыдущие инструменты');
      button.innerHTML = '<svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m' + (index ? '9 5 7 7-7 7' : '15 5-7 7 7 7') + '"/></svg>';
    });
    toolRail.parentNode.insertBefore(toolStrip, toolRail);
    toolStrip.appendChild(toolPrev);
    toolStrip.appendChild(toolRail);
    toolStrip.appendChild(toolNext);
    function updateToolScroll() {
      var overflow = toolRail.scrollWidth - toolRail.clientWidth > 2;
      toolPrev.disabled = !overflow || toolRail.scrollLeft <= 2;
      toolNext.disabled = !overflow || toolRail.scrollLeft >= toolRail.scrollWidth - toolRail.clientWidth - 2;
    }
    function scheduleToolScroll() { window.requestAnimationFrame(updateToolScroll); }
    toolRail.addEventListener('scroll', updateToolScroll, { passive: true });
    toolRail.addEventListener('focusin', function (event) {
      if (event.target.matches('button')) event.target.scrollIntoView({ block: 'nearest', inline: 'nearest' });
      window.requestAnimationFrame(updateToolScroll);
    });
    var toolResizeObserver = typeof ResizeObserver === 'function' ? new ResizeObserver(scheduleToolScroll) : null;
    if (toolResizeObserver) toolResizeObserver.observe(toolRail);
    window.addEventListener('resize', scheduleToolScroll);
    scheduleToolScroll();

    var el = {
      file: root.querySelector('[data-mss-file]'),
      drop: root.querySelector('[data-mss-drop]'),
      list: root.querySelector('[data-mss-list]'),
      count: root.querySelector('[data-mss-count]'),
      preview: root.querySelector('[data-mss-preview]'),
      previewName: root.querySelector('[data-mss-preview-name]'),
      previewSubtitle: root.querySelector('[data-mss-preview-subtitle]'),
      presets: root.querySelector('[data-mss-presets]'),
      summary: root.querySelector('[data-mss-summary]'),
      toast: root.querySelector('[data-mss-toast]'),
      filterNote: root.querySelector('[data-mss-filter-note]')
    };

    function selected() { return items.find(function (item) { return item.id === selectedId; }) || null; }
    function selectedRaster(item) {
      return item && item.options.rasterLayers.find(function (entry) { return entry.id === selectedRasterId; }) || null;
    }
    function selectedLayerId(item) {
      var entry = item && item.options.annotations[selectedLayerIndex];
      return entry && entry.layerId ? entry.layerId : null;
    }
    function restoreLayerSelection(item, layerId) {
      selectedLayerIndex = layerId == null ? -1 : item.options.annotations.findIndex(function (entry) { return entry.layerId === layerId; });
      if (!selectedRaster(item)) selectedRasterId = null;
    }
    function remember(item) {
      item.history.push(copyOptions(item.options));
      if (item.history.length > 20) item.history.shift();
      item.future.length = 0;
      pruneRasterSources(item);
    }
    function undo(item) {
      if (!item || !item.history.length || running) return;
      var layerId = selectedLayerId(item);
      item.future.push(copyOptions(item.options));
      item.options = item.history.pop();
      restoreLayerSelection(item, layerId);
      pruneRasterSources(item);
      item.cropMode = false;
      item.cropDraft = null;
      markDirty(item);
      renderAll();
    }
    function redo(item) {
      if (!item || !item.future.length || running) return;
      var layerId = selectedLayerId(item);
      item.history.push(copyOptions(item.options));
      item.options = item.future.pop();
      restoreLayerSelection(item, layerId);
      pruneRasterSources(item);
      item.cropMode = false;
      item.cropDraft = null;
      markDirty(item);
      renderAll();
    }
    function readyItems() { return items.filter(function (item) { return item.status === 'ready' && item.result && item.result.bytes <= MAX_BYTES; }); }
    function setToast(text) {
      if (toastTimer) window.clearTimeout(toastTimer);
      el.toast.textContent = text || '';
      if (text) toastTimer = window.setTimeout(function () { el.toast.textContent = ''; }, 3500);
    }
    function retouchSourceOverLimit(art) {
      var image = art && art.querySelector('.mss-before');
      return !!(image && image.naturalWidth && image.naturalHeight &&
        image.naturalWidth * image.naturalHeight > RETOUCH_SOURCE_LIMIT_PIXELS);
    }
    function cloneSourceOverLimit(art) {
      var image = art && art.querySelector('.mss-before');
      return !!(image && image.naturalWidth && image.naturalHeight &&
        image.naturalWidth * image.naturalHeight > CLONE_SOURCE_LIMIT_PIXELS);
    }
    function showRetouchSourceLimit() {
      var tip = root.querySelector('[data-mss-tool-tip]');
      tip.textContent = RETOUCH_SOURCE_LIMIT_TEXT;
      tip.classList.add('is-limit');
      setToast(RETOUCH_SOURCE_LIMIT_TEXT);
    }
    function revokeAfterRender(url) {
      if (url) window.setTimeout(function () { URL.revokeObjectURL(url); }, 1000);
    }
    function releaseResult(item) {
      revokeAfterRender(item.resultUrl);
      item.resultUrl = null;
      item.result = null;
    }
    function markDirty(item) {
      pruneRasterSources(item);
      releaseResult(item);
      item.error = '';
      item.status = isEligibleFile(item.file) ? 'pending' : 'error';
      item.stage = '';
    }
    function itemStatus(item) {
      if (item.status === 'ready') return '<span class="mss-status mss-status-ready">Готово</span>';
      if (item.status === 'processing') return '<span class="mss-status mss-status-working">' + escapeHtml(stageLabel(item.stage)) + '…</span>';
      if (item.status === 'error') return '<span class="mss-status mss-status-error">Ошибка</span>';
      return '<span class="mss-status">В очереди</span>';
    }
    function renderList() {
      el.count.textContent = String(items.length);
      if (!items.length) {
        el.list.innerHTML = '<div class="mss-empty"><span aria-hidden="true">▤</span><strong>Пока нет файлов</strong><p>Добавьте один или сразу несколько скриншотов.</p></div>';
        return;
      }
      el.list.innerHTML = items.map(function (item) {
        var active = item.id === selectedId;
        var thumb = item.thumbUrl ? '<img src="' + escapeHtml(item.thumbUrl) + '" alt="" loading="lazy">' : '<span class="mss-thumb-empty" aria-hidden="true">▧</span>';
        var meta = sizeLabel(item.file.size) + (item.result ? ' → ' + sizeLabel(item.result.bytes) : '');
        return '<div class="mss-item' + (active ? ' is-selected' : '') + '"><button class="mss-item-main" type="button" data-mss-select="' + item.id + '" aria-pressed="' + active + '"><span class="mss-thumb">' + thumb + '</span><span class="mss-item-copy"><strong title="' + escapeHtml(item.file.name) + '">' + escapeHtml(item.file.name) + '</strong><span>' + escapeHtml(meta) + '</span>' + itemStatus(item) + (item.status === 'processing' ? '<span class="mss-progress" aria-hidden="true"><i></i></span>' : '') + '</span></button><button class="mss-remove" type="button" data-mss-remove="' + item.id + '" aria-label="Удалить ' + escapeHtml(item.file.name) + '" title="Удалить">×</button></div>';
      }).join('');
    }
    function filterCss(item) {
      var base = typeof core.filterCss === 'function' ? core.filterCss(item.options) : 'none';
      return base + (item.options.smoothing ? ' blur(' + (item.options.smoothing * 0.12) + 'px)' : '');
    }
    function imageBounds(art) {
      var img = art && art.querySelector('.mss-before');
      if (!img || !img.naturalWidth || !img.naturalHeight) return null;
      var width = art.clientWidth;
      var height = art.clientHeight;
      if (!width || !height) return null;
      var scale = Math.min(width / img.naturalWidth, height / img.naturalHeight);
      var fitWidth = img.naturalWidth * scale;
      var fitHeight = img.naturalHeight * scale;
      return { x: (width - fitWidth) / 2, y: (height - fitHeight) / 2, width: fitWidth, height: fitHeight };
    }
    function displayedBounds(art, rotation) {
      var bounds = imageBounds(art);
      if (!bounds) return null;
      if (rotation !== 90 && rotation !== 270) return bounds;
      var scale = Math.min(1, art.clientWidth / bounds.height, art.clientHeight / bounds.width);
      var width = bounds.height * scale;
      var height = bounds.width * scale;
      return { x: (art.clientWidth - width) / 2, y: (art.clientHeight - height) / 2, width: width, height: height, rotationScale: scale };
    }
    function sourceCropFromDisplay(rect, rotation) {
      if (rotation === 90) return { x: rect.y, y: 1 - rect.x - rect.width, width: rect.height, height: rect.width };
      if (rotation === 180) return { x: 1 - rect.x - rect.width, y: 1 - rect.y - rect.height, width: rect.width, height: rect.height };
      if (rotation === 270) return { x: 1 - rect.y - rect.height, y: rect.x, width: rect.height, height: rect.width };
      return rect;
    }
    function displayCropFromSource(rect, rotation) {
      if (rotation === 90) return { x: 1 - rect.y - rect.height, y: rect.x, width: rect.height, height: rect.width };
      if (rotation === 180) return { x: 1 - rect.x - rect.width, y: 1 - rect.y - rect.height, width: rect.width, height: rect.height };
      if (rotation === 270) return { x: rect.y, y: 1 - rect.x - rect.width, width: rect.height, height: rect.width };
      return rect;
    }
    function constrainPan(art) {
      if (!art) return;
      var zoom = zoomPercent / 100;
      panX = Math.max(-art.clientWidth * (zoom - 1) / 2, Math.min(art.clientWidth * (zoom - 1) / 2, panX));
      panY = Math.max(-art.clientHeight * (zoom - 1) / 2, Math.min(art.clientHeight * (zoom - 1) / 2, panY));
    }
    function applyView() {
      var art = root.querySelector('[data-mss-compare-art]');
      var comparison = root.querySelector('[data-mss-compare]');
      if (!comparison || !art) return;
      constrainPan(art);
      comparison.style.setProperty('--mss-zoom', String(zoomPercent / 100));
      comparison.style.setProperty('--mss-pan-x', panX + 'px');
      comparison.style.setProperty('--mss-pan-y', panY + 'px');
      syncPreviewGeometry();
    }
    function displayPointAt(event, art, item) {
      var visible = displayedBounds(art, item.options.rotation);
      if (!visible) return null;
      var screen = art.getBoundingClientRect();
      var zoom = zoomPercent / 100;
      var x = (event.clientX - screen.left - art.clientWidth / 2 - panX) / zoom + art.clientWidth / 2;
      var y = (event.clientY - screen.top - art.clientHeight / 2 - panY) / zoom + art.clientHeight / 2;
      var displayX = (x - visible.x) / visible.width;
      var displayY = (y - visible.y) / visible.height;
      if (displayX < 0 || displayX > 1 || displayY < 0 || displayY > 1) return null;
      return { x: displayX, y: displayY };
    }
    function sourcePointAt(event, art, item) {
      var display = displayPointAt(event, art, item);
      if (!display) return null;
      var source = sourceCropFromDisplay({ x: display.x, y: display.y, width: 0, height: 0 }, item.options.rotation);
      return { x: Math.max(0, Math.min(1, source.x)), y: Math.max(0, Math.min(1, source.y)) };
    }
    function zoomTo(next, clientX, clientY) {
      var art = root.querySelector('[data-mss-compare-art]');
      if (!art || !selected()) return;
      var previous = zoomPercent / 100;
      var value = Math.max(100, Math.min(500, next));
      if (value === zoomPercent) return;
      var rect = art.getBoundingClientRect();
      var x = clientX == null ? 0 : clientX - rect.left - art.clientWidth / 2;
      var y = clientY == null ? 0 : clientY - rect.top - art.clientHeight / 2;
      var ratio = value / 100 / previous;
      panX = x - ratio * (x - panX);
      panY = y - ratio * (y - panY);
      zoomPercent = value;
      applyView();
      renderActions();
    }
    function pixelDistanceToSegment(point, a, b, scaleX, scaleY) {
      var ax = a.x * scaleX; var ay = a.y * scaleY;
      var bx = b.x * scaleX; var by = b.y * scaleY;
      var px = point.x * scaleX; var py = point.y * scaleY;
      var dx = bx - ax; var dy = by - ay;
      var factor = dx * dx + dy * dy ? Math.max(0, Math.min(1, ((px - ax) * dx + (py - ay) * dy) / (dx * dx + dy * dy))) : 0;
      return Math.hypot(px - (ax + factor * dx), py - (ay + factor * dy));
    }
    function annotationAt(item, point, art) {
      var bounds = displayedBounds(art, item.options.rotation);
      if (!bounds) return -1;
      var scaleX = bounds.width * zoomPercent / 100;
      var scaleY = bounds.height * zoomPercent / 100;
      var list = item.options.annotations;
      for (var i = list.length - 1; i >= 0; i--) {
        var entry = list[i]; var pts = entry.points;
        if (entry.visible === false) continue;
        var threshold = Math.max(11, entry.width * Math.min(scaleX, scaleY) / 2 + 7);
        if (entry.type === 'text') {
          var textWidth = Math.max(threshold, (entry.text || '').length * entry.width * Math.min(scaleX, scaleY) * 1.6);
          var textHeight = Math.max(threshold, entry.width * Math.min(scaleX, scaleY) * 3);
          if (point.x * scaleX >= pts[0].x * scaleX - threshold && point.x * scaleX <= pts[0].x * scaleX + textWidth &&
              point.y * scaleY >= pts[0].y * scaleY - textHeight && point.y * scaleY <= pts[0].y * scaleY + threshold) return i;
        } else if (entry.type === 'redact' || entry.type === 'rect') {
          var x0 = Math.min(pts[0].x, pts[1].x); var x1 = Math.max(pts[0].x, pts[1].x);
          var y0 = Math.min(pts[0].y, pts[1].y); var y1 = Math.max(pts[0].y, pts[1].y);
          if (entry.type === 'redact' && point.x >= x0 && point.x <= x1 && point.y >= y0 && point.y <= y1) return i;
          var nearX = Math.min(Math.abs(point.x - x0), Math.abs(point.x - x1)) * scaleX <= threshold && point.y >= y0 && point.y <= y1;
          var nearY = Math.min(Math.abs(point.y - y0), Math.abs(point.y - y1)) * scaleY <= threshold && point.x >= x0 && point.x <= x1;
          if (nearX || nearY) return i;
        } else {
          for (var j = 0; j < pts.length - 1; j++) {
            if (pixelDistanceToSegment(point, pts[j], pts[j + 1], scaleX, scaleY) <= threshold) return i;
          }
          if (pts.length === 1 && Math.hypot((point.x - pts[0].x) * scaleX, (point.y - pts[0].y) * scaleY) <= threshold) return i;
        }
      }
      return -1;
    }
    function rasterAt(item, point) {
      var list = item.options.rasterLayers;
      for (var i = list.length - 1; i >= 0; i--) {
        var entry = list[i];
        if (entry.visible !== false && point.x >= entry.x && point.x <= entry.x + entry.width &&
            point.y >= entry.y && point.y <= entry.y + entry.height) return i;
      }
      return -1;
    }
    function drawRasterPreview(context, item, bounds) {
      if (!bounds || item.status === 'ready') return;
      item.options.rasterLayers.forEach(function (entry) {
        if (entry.visible === false) return;
        var source = item.rasterSources.get(entry.id);
        if (!source || !source.image.complete || !source.image.naturalWidth) return;
        var x = bounds.x + entry.x * bounds.width;
        var y = bounds.y + entry.y * bounds.height;
        var width = entry.width * bounds.width;
        var height = entry.height * bounds.height;
        context.save();
        context.globalAlpha = entry.opacity;
        context.drawImage(source.image, x, y, width, height);
        context.restore();
        if (entry.id === selectedRasterId) {
          context.save();
          context.setLineDash([5, 4]);
          context.lineWidth = 2;
          context.strokeStyle = '#ffffff';
          context.strokeRect(x, y, width, height);
          context.strokeStyle = '#6d42db';
          context.lineDashOffset = 4.5;
          context.strokeRect(x, y, width, height);
          context.restore();
        }
      });
    }
    function drawAnnotationPreview(art, item) {
      var canvas = art.querySelector('[data-mss-annotation-canvas]');
      if (!canvas || !item) return;
      var before = art.querySelector('.mss-before');
      if (!before || !before.naturalWidth || !before.naturalHeight) return;
      // Bound the interactive overlay independently of the source image size.
      var dpr = Math.min(2, window.devicePixelRatio || 1,
        Math.sqrt(1000000 / Math.max(1, art.clientWidth * art.clientHeight)));
      var width = Math.max(1, Math.floor(art.clientWidth * dpr));
      var height = Math.max(1, Math.floor(art.clientHeight * dpr));
      if (canvas.width !== width) canvas.width = width;
      if (canvas.height !== height) canvas.height = height;
      var context = canvas.getContext('2d');
      context.clearRect(0, 0, width, height);
      context.save();
      var annotations = item.status === 'ready' ? [] : item.options.annotations.filter(function (entry) { return entry.visible !== false; });
      if (item.drawingDraft) annotations.push(item.drawingDraft);
      var hasClones = annotations.some(function (entry) { return entry.type === 'clone'; });
      var hasRetouches = annotations.some(function (entry) { return entry.type === 'retouch'; });
      if (hasClones && hasRetouches) {
        try {
          core.paintPreviewCloneRetouches(context, before, annotations, imageBounds(art),
            core.filterCss(item.options), item.options.smoothing, dpr, cloneRetouchPreviewCache);
        } catch (error) {
          if (!error || ['CLONE_TOO_LARGE', 'RETOUCH_UNSUPPORTED'].indexOf(error.code) < 0) throw error;
          if (error.code === 'RETOUCH_UNSUPPORTED') {
            canRetouch = false;
            var button = root.querySelector('[data-mss-tool="retouch"]');
            if (button) button.disabled = true;
          }
          activeTool = 'hand';
          clonePickMode = false;
          item.drawingDraft = null;
          setToast(messageForError(error));
          renderControls();
          context.restore();
          return;
        }
      } else if (hasClones) {
        try {
          core.paintPreviewClones(context, art.querySelector('.mss-before'), annotations,
            imageBounds(art), core.filterCss(item.options), dpr, clonePreviewCache);
        } catch (error) {
          if (!error || ['CLONE_TOO_LARGE', 'CLONE_UNSUPPORTED'].indexOf(error.code) < 0) throw error;
          activeTool = 'hand';
          clonePickMode = false;
          item.drawingDraft = null;
          setToast(messageForError(error));
          renderControls();
          context.restore();
          return;
        }
      }
      if (hasRetouches && !hasClones) {
        try {
          core.paintPreviewRetouches(context, art.querySelector('.mss-after'), annotations,
            imageBounds(art), filterCss(item), dpr, retouchPreviewCache);
        } catch (error) {
          if (!error || error.code !== 'RETOUCH_UNSUPPORTED') throw error;
          canRetouch = false;
          activeTool = 'hand';
          item.drawingDraft = null;
          setToast(messageForError(error));
          var retouchButton = root.querySelector('[data-mss-tool="retouch"]');
          if (retouchButton) retouchButton.disabled = true;
          renderControls();
          context.restore();
          return;
        }
      }
      context.scale(dpr, dpr);
      drawRasterPreview(context, item, imageBounds(art));
      if (annotations.length) core.paintPreviewAnnotations(context, annotations, before.naturalWidth, before.naturalHeight, imageBounds(art));
      if (activeTool === 'clone' && item.cloneSource && item.status !== 'ready') {
        var markerBounds = imageBounds(art);
        var markerX = markerBounds.x + item.cloneSource.x * markerBounds.width;
        var markerY = markerBounds.y + item.cloneSource.y * markerBounds.height;
        context.save();
        context.strokeStyle = '#ffffff';
        context.lineWidth = 2;
        context.beginPath();
        context.arc(markerX, markerY, 8, 0, Math.PI * 2);
        context.moveTo(markerX - 13, markerY); context.lineTo(markerX + 13, markerY);
        context.moveTo(markerX, markerY - 13); context.lineTo(markerX, markerY + 13);
        context.stroke();
        context.restore();
      }
      context.restore();
    }
    function queueRetouchPreview(art, item) {
      if (retouchPreviewFrame) return;
      retouchPreviewFrame = window.requestAnimationFrame(function () {
        retouchPreviewFrame = 0;
        if (art.isConnected && selected() === item) drawAnnotationPreview(art, item);
      });
    }
    function syncPreviewGeometry() {
      var item = selected();
      var art = root.querySelector('[data-mss-compare-art]');
      if (!item || !art) return;
      var bounds = displayedBounds(art, item.options.rotation);
      if (!bounds) return;
      art.style.setProperty('--mss-rotation-scale', String(bounds.rotationScale || 1));
      drawAnnotationPreview(art, item);
      var overlay = art.querySelector('[data-mss-crop-overlay]');
      var crop = item.cropDraft || item.options.crop;
      if (!overlay || !crop || (!item.cropMode && !item.options.crop)) {
        if (overlay) overlay.hidden = true;
        return;
      }
      var displayCrop = displayCropFromSource(crop, item.options.rotation);
      overlay.hidden = false;
      var zoom = zoomPercent / 100;
      overlay.style.left = (art.clientWidth / 2 + panX + (bounds.x + displayCrop.x * bounds.width - art.clientWidth / 2) * zoom) + 'px';
      overlay.style.top = (art.clientHeight / 2 + panY + (bounds.y + displayCrop.y * bounds.height - art.clientHeight / 2) * zoom) + 'px';
      overlay.style.width = (displayCrop.width * bounds.width * zoom) + 'px';
      overlay.style.height = (displayCrop.height * bounds.height * zoom) + 'px';
    }
    function renderPreview() {
      core.disposePreviewRetouchCache(retouchPreviewCache);
      core.disposePreviewCloneCache(clonePreviewCache);
      core.disposePreviewCloneRetouchCache(cloneRetouchPreviewCache);
      var item = selected();
      if (!item) {
        el.previewName.textContent = 'Предпросмотр';
        el.previewSubtitle.textContent = 'Добавьте изображение, чтобы увидеть сравнение';
        el.preview.innerHTML = '<div class="mss-preview-empty"><span aria-hidden="true">▧</span><p>Здесь появится ваш скриншот и результат сжатия.</p></div>';
        return;
      }
      el.previewName.textContent = item.file.name;
      el.previewSubtitle.textContent = (item.status === 'ready' ? 'Готово' : 'Оригинал') + ' · ' + sizeLabel(item.file.size);
      if (!item.originalUrl) {
        el.preview.innerHTML = '<div class="mss-preview-empty mss-preview-error"><p>' + escapeHtml(item.error || 'Этот формат не поддерживается.') + '</p></div>';
        return;
      }
      var resultReady = item.status === 'ready' && item.resultUrl;
      var rightUrl = resultReady ? item.resultUrl : item.originalUrl;
      var rightFilter = resultReady ? '' : ' style="filter:' + escapeHtml(filterCss(item)) + '"';
      var rightLabel = resultReady ? 'Результат' : 'Фильтр · до сжатия';
      var cropResult = resultReady && !!item.options.crop;
      var resultMeta = resultReady ? '<span>' + escapeHtml(item.result.width + ' × ' + item.result.height) + '</span><span>' + escapeHtml((item.result.mimeType || '').replace('image/', '').toUpperCase()) + '</span><strong>' + escapeHtml(sizeLabel(item.file.size) + ' → ' + sizeLabel(item.result.bytes)) + '</strong>' + (item.result.downscaled ? '<span>Размер уменьшен</span>' : '') : '<span>Финальный размер появится после обработки</span>';
      var warnings = resultReady && Array.isArray(item.result.warnings) ? item.result.warnings.map(function (warning) {
        var duplicateCloneTip = warning === 'Штамп копирует существующие пиксели, но не восстанавливает отсутствующие детали автоматически.';
        return '<p class="mss-result-warning' + (duplicateCloneTip ? ' is-clone-explainer' : '') + '">' + escapeHtml(warning) + '</p>';
      }).join('') : '';
      el.preview.innerHTML = '<div class="mss-compare' + (splitPercent > 0 ? ' is-comparing' : '') + (resultReady ? ' is-result-ready' : '') + (cropResult ? ' is-crop-result' : '') + '" data-mss-compare style="--mss-split:' + splitPercent + '%;--mss-zoom:' + zoomPercent / 100 + ';--mss-pan-x:' + panX + 'px;--mss-pan-y:' + panY + 'px;--mss-before-rotation:' + item.options.rotation + 'deg;--mss-after-rotation:' + (resultReady ? 0 : item.options.rotation) + 'deg"><div class="mss-compare-art' + (item.cropMode ? ' is-cropping' : '') + '" data-mss-compare-art><div class="mss-after-stage"><img class="mss-after" src="' + escapeHtml(rightUrl) + '" alt="' + escapeHtml(rightLabel + ': ' + item.file.name) + '"' + rightFilter + '><canvas class="mss-annotation-canvas" data-mss-annotation-canvas aria-hidden="true"></canvas></div><div class="mss-before-stage"><img class="mss-before" src="' + escapeHtml(item.originalUrl) + '" alt="' + escapeHtml('Оригинал: ' + item.file.name) + '"></div><span class="mss-image-label mss-label-before">Оригинал</span><span class="mss-image-label mss-label-after">' + escapeHtml(cropResult ? 'Готовый кадр' : rightLabel) + '</span><span class="mss-split-line" aria-hidden="true"><i>↔</i></span><span class="mss-crop-overlay" data-mss-crop-overlay hidden></span></div><label class="mss-compare-control"><span>Сравнение</span><input type="range" min="0" max="100" value="' + splitPercent + '" data-mss-compare-range aria-label="Граница сравнения оригинала и результата"><output data-mss-compare-value>' + splitPercent + '%</output></label></div><div class="mss-result-meta">' + resultMeta + '</div>' + warnings + (item.error ? '<p class="mss-inline-error" role="alert">' + escapeHtml(item.error) + '</p>' : '');
      el.preview.querySelector('[data-mss-compare-art]').classList.add('is-tool-' + (item.cropMode ? 'crop' : activeTool));
      var before = el.preview.querySelector('.mss-before');
      before.addEventListener('load', function () {
        syncPreviewGeometry();
        if (selectedId === item.id && activeTool === 'retouch' && retouchSourceOverLimit(before.closest('[data-mss-compare-art]'))) {
          renderControls();
          setToast(RETOUCH_SOURCE_LIMIT_TEXT);
        } else if (selectedId === item.id && activeTool === 'clone' && cloneSourceOverLimit(before.closest('[data-mss-compare-art]'))) {
          renderControls();
          setToast(CLONE_SOURCE_LIMIT_TEXT);
        }
      }, { once: true });
      el.preview.querySelector('.mss-after').addEventListener('load', syncPreviewGeometry, { once: true });
      window.requestAnimationFrame(syncPreviewGeometry);
    }
    function renderControls() {
      var item = selected();
      var editable = !!(item && isEligibleFile(item.file) && !running);
      var options = item ? item.options : defaultOptions();
      el.presets.innerHTML = PRESETS.map(function (entry) {
        var active = options.preset === entry[0];
        return '<button type="button" data-mss-preset="' + entry[0] + '" class="mss-preset' + (active ? ' is-active' : '') + '" aria-pressed="' + active + '"' + (!editable ? ' disabled' : '') + '>' + escapeHtml(entry[1]) + '</button>';
      }).join('');
      root.querySelectorAll('[data-mss-slider]').forEach(function (input) {
        input.value = String(options[input.dataset.mssSlider]);
        input.disabled = !editable;
      });
      root.querySelectorAll('[data-mss-value]').forEach(function (output) { output.textContent = String(options[output.dataset.mssValue]); });
      var format = root.querySelector('[data-mss-format]');
      format.value = options.outputFormat;
      format.disabled = !editable;
      root.querySelector('[data-mss-reset]').disabled = !editable;
      root.querySelector('[data-mss-undo]').disabled = !editable || !item.history.length;
      root.querySelector('[data-mss-redo]').disabled = !editable || !item.future.length;
      root.querySelector('[data-mss-rotate-left]').disabled = !editable;
      root.querySelector('[data-mss-rotate-right]').disabled = !editable;
      root.querySelectorAll('[data-mss-tool]').forEach(function (button) {
        var active = button.dataset.mssTool === activeTool && !(item && item.cropMode);
        button.disabled = !editable || button.dataset.mssTool === 'retouch' && !canRetouch;
        button.classList.toggle('is-active', active);
        button.setAttribute('aria-pressed', String(active));
      });
      var tools = {
        hand: ['Рука', 'Тяните фото; два пальца — движение и масштаб. Есть кнопки +/− и стрелки.'],
        select: ['Выбор', 'Нажмите на пометку или дополнительное изображение и перетащите. Стрелки справа — альтернатива перетаскиванию.'],
        stroke: ['Кисть', 'Рисуйте одним пальцем или мышью. Два пальца двигают и масштабируют фото без мазка.'],
        retouch: ['Сгладить', 'Мягкое размытие вдоль мазка, не восстановление деталей. Два пальца двигают и масштабируют фото.'],
        clone: ['Штамп', 'Копирует пиксели без размытия; не восстанавливает детали автоматически.'],
        erase: ['Ластик', 'Нажмите на пометку, чтобы удалить её.'],
        arrow: ['Стрелка', 'Проведите от начала к кончику.'],
        rect: ['Рамка', 'Выделите область рамкой.'],
        redact: ['Закрыть область', 'Закрасьте область перед публикацией.'],
        text: ['Текст', 'Введите надпись и нажмите на фото.']
      };
      var toolCopy = item && item.cropMode ? ['Кадр', 'Выделите область для обрезки.'] : tools[activeTool];
      root.querySelector('[data-mss-tool-name]').textContent = toolCopy[0];
      var toolTip = root.querySelector('[data-mss-tool-tip]');
      var retouchLimited = activeTool === 'retouch' && !!item && retouchSourceOverLimit(root.querySelector('[data-mss-compare-art]'));
      var cloneLimited = activeTool === 'clone' && !!item && cloneSourceOverLimit(root.querySelector('[data-mss-compare-art]'));
      toolTip.textContent = retouchLimited ? RETOUCH_SOURCE_LIMIT_TEXT : cloneLimited ? CLONE_SOURCE_LIMIT_TEXT : toolCopy[1];
      toolTip.classList.toggle('is-limit', retouchLimited || cloneLimited);
      var drawFields = root.querySelector('.mss-draw-fields');
      drawFields.hidden = !editable || ['hand', 'select', 'erase'].indexOf(activeTool) >= 0 || !!(item && item.cropMode);
      drawFields.classList.toggle('is-retouch', activeTool === 'retouch');
      root.querySelector('[data-mss-color-wrap]').hidden = activeTool === 'retouch' || activeTool === 'clone';
      root.querySelector('[data-mss-retouch-strength-wrap]').hidden = activeTool !== 'retouch';
      root.querySelector('[data-mss-retouch-strength]').value = String(retouchStrength);
      root.querySelector('[data-mss-retouch-strength-value]').textContent = String(retouchStrength);
      root.querySelector('[data-mss-draw-text-wrap]').hidden = !editable || activeTool !== 'text' || !!(item && item.cropMode);
      root.querySelector('[data-mss-draw-text]').value = drawText;
      root.querySelector('[data-mss-draw-color]').value = drawColor;
      root.querySelector('[data-mss-draw-size]').max = activeTool === 'retouch' || activeTool === 'clone' ? '80' : '40';
      root.querySelector('[data-mss-draw-size]').value = String(activeTool === 'retouch' ? retouchSize : activeTool === 'clone' ? cloneSize : drawSize);
      root.querySelector('[data-mss-draw-size-value]').textContent = String(activeTool === 'retouch' ? retouchSize : activeTool === 'clone' ? cloneSize : drawSize);
      root.querySelector('[data-mss-draw-size]').closest('label').firstChild.textContent = activeTool === 'retouch' || activeTool === 'clone' ? 'Размер ' : 'Толщина ';
      root.querySelector('[data-mss-opacity-wrap]').hidden = activeTool === 'retouch' || activeTool === 'clone' || activeTool === 'redact' || !!(item && item.cropMode);
      root.querySelector('[data-mss-draw-opacity]').value = String(drawOpacity);
      root.querySelector('[data-mss-draw-opacity-value]').textContent = drawOpacity + '%';
      var cloneWrap = root.querySelector('[data-mss-clone-source-wrap]');
      cloneWrap.hidden = !editable || activeTool !== 'clone' || !!(item && item.cropMode);
      var clonePick = root.querySelector('[data-mss-clone-pick]');
      clonePick.disabled = !editable || cloneLimited;
      clonePick.setAttribute('aria-pressed', String(clonePickMode));
      clonePick.classList.toggle('is-active', clonePickMode);
      root.querySelector('[data-mss-clone-source-value]').textContent = item && item.cloneSource ?
        'Источник: ' + Math.round(item.cloneSource.x * 100) + '% × ' + Math.round(item.cloneSource.y * 100) + '%' : 'Источник не выбран';
      var cropButton = root.querySelector('[data-mss-crop]');
      cropButton.disabled = !editable;
      cropButton.setAttribute('aria-pressed', String(!!(item && item.cropMode)));
      cropButton.classList.toggle('is-active', !!(item && item.cropMode));
      root.querySelector('[data-mss-crop-clear]').hidden = !item || !item.options.crop;
      root.querySelector('[data-mss-crop-clear]').disabled = !editable;
      root.querySelector('[data-mss-crop-hint]').hidden = !item || !item.cropMode;
      root.querySelector('[data-mss-apply-all]').disabled = !editable || items.length < 2;
      root.querySelector('[data-mss-apply-all]').hidden = items.length < 2;
      root.querySelector('.mss-control-footer').hidden = items.length < 2;
      var processOne = root.querySelector('[data-mss-process-one]');
      processOne.hidden = items.length < 2;
      processOne.textContent = 'Обработать выбранный файл';
      processOne.disabled = !item || !isEligibleFile(item.file) || item.status === 'ready' || running;
      el.filterNote.textContent = !item ? '' : item.status === 'ready' ? 'Готово — скачайте файл или измените настройки для новой обработки.' : item.options.crop ? 'Кадрирование применится при обработке.' : 'Сравните оригинал и фильтр, затем обработайте файл.';
      renderLayers(item);
    }
    function nextVectorIndex(list, index) {
      if (!list[index] || list[index].type === 'retouch' || list[index].type === 'clone') return -1;
      for (var next = index + 1; next < list.length; next++) {
        if (list[next].type !== 'retouch' && list[next].type !== 'clone') return next;
      }
      return -1;
    }
    function renderLayers(item) {
      var target = root.querySelector('[data-mss-layers]');
      if (!target) return;
      var list = item ? item.options.annotations : [];
      if (selectedLayerIndex >= list.length) selectedLayerIndex = -1;
      var names = { stroke: 'Кисть', retouch: 'Сглаживание', clone: 'Штамп', arrow: 'Стрелка', rect: 'Рамка', redact: 'Закрытие', text: 'Текст' };
      list.forEach(function (entry) { if (!entry.layerId) entry.layerId = nextLayerId++; });
      // Raster edits are painted below imported images and vector marks.
      // Group the list by actual composite order, not by creation order.
      var displayOrder = [];
      for (var i = list.length - 1; i >= 0; i--) if (list[i].type !== 'retouch' && list[i].type !== 'clone') displayOrder.push(i);
      for (var j = list.length - 1; j >= 0; j--) if (list[j].type === 'retouch') displayOrder.push(j);
      for (var k = list.length - 1; k >= 0; k--) if (list[k].type === 'clone') displayOrder.push(k);
      var rasterInsertAt = displayOrder.findIndex(function (index) { return list[index].type === 'retouch' || list[index].type === 'clone'; });
      if (rasterInsertAt < 0) rasterInsertAt = displayOrder.length;
      var rows = displayOrder.map(function (index) {
        var entry = list[index];
        var selectedLayer = index === selectedLayerIndex;
        var label = (names[entry.type] || 'Пометка') + ' ' + entry.layerId;
        if (entry.type === 'text') label += ': ' + entry.text;
        var canMoveUp = nextVectorIndex(list, index) >= 0;
        var upLabel = entry.type === 'retouch' || entry.type === 'clone' ? 'Растровые правки всегда под пометками' : canMoveUp ? 'Поднять ' + label + ' выше' : label + ' уже наверху';
        return '<div class="mss-layer' + (selectedLayer ? ' is-selected' : '') + (entry.visible === false ? ' is-hidden' : '') + '">' +
          '<button type="button" class="mss-layer-select" data-mss-layer-select="' + index + '" aria-pressed="' + selectedLayer + '" title="' + escapeHtml(label) + '"><span class="mss-layer-swatch' + (entry.type === 'retouch' || entry.type === 'clone' ? ' mss-layer-swatch-retouch' : '') + '"' + (entry.type === 'retouch' || entry.type === 'clone' ? ' aria-hidden="true">' + (entry.type === 'clone' ? '◉' : '≈') : ' style="--layer-color:' + escapeHtml(entry.color) + '">') + '</span><span class="mss-layer-name">' + escapeHtml(label) + '</span></button>' +
          '<button type="button" class="mss-layer-action" data-mss-layer-visible="' + index + '" aria-label="' + (entry.visible === false ? 'Показать ' : 'Скрыть ') + escapeHtml(label) + '" aria-pressed="' + (entry.visible !== false) + '" title="' + (entry.visible === false ? 'Показать' : 'Скрыть') + '">' + (entry.visible === false ? '◌' : '◉') + '</button>' +
          '<button type="button" class="mss-layer-action" data-mss-layer-up="' + index + '" aria-label="' + escapeHtml(upLabel) + '" title="' + escapeHtml(upLabel) + '"' + (canMoveUp ? '' : ' disabled') + '>↑</button>' +
          '<button type="button" class="mss-layer-action mss-layer-remove" data-mss-layer-remove="' + index + '" aria-label="Удалить ' + escapeHtml(label) + '" title="Удалить">×</button></div>';
      });
      var rasters = item ? item.options.rasterLayers : [];
      var rasterRows = rasters.slice().reverse().map(function (entry) {
        var source = item.rasterSources.get(entry.id);
        var label = source ? source.name : 'Изображение ' + entry.id;
        var index = rasters.indexOf(entry);
        var selectedLayer = entry.id === selectedRasterId;
        return '<div class="mss-layer mss-layer-raster' + (selectedLayer ? ' is-selected' : '') + (entry.visible === false ? ' is-hidden' : '') + '">' +
          '<button type="button" class="mss-layer-select" data-mss-raster-select="' + entry.id + '" aria-pressed="' + selectedLayer + '" title="' + escapeHtml(label) + '"><span class="mss-layer-swatch mss-layer-raster-image" aria-hidden="true"><img src="' + escapeHtml(source ? source.url : '') + '" alt=""></span><span class="mss-layer-name">' + escapeHtml(label) + '</span></button>' +
          '<button type="button" class="mss-layer-action" data-mss-raster-visible="' + entry.id + '" aria-label="' + (entry.visible === false ? 'Показать ' : 'Скрыть ') + escapeHtml(label) + '" aria-pressed="' + (entry.visible !== false) + '">' + (entry.visible === false ? '◌' : '◉') + '</button>' +
          '<button type="button" class="mss-layer-action" data-mss-raster-up="' + entry.id + '" aria-label="Поднять ' + escapeHtml(label) + ' выше"' + (index < rasters.length - 1 ? '' : ' disabled') + '>↑</button>' +
          '<button type="button" class="mss-layer-action mss-layer-remove" data-mss-raster-remove="' + entry.id + '" aria-label="Удалить ' + escapeHtml(label) + '">×</button></div>';
      });
      var activeEntry = selectedLayerIndex >= 0 ? list[selectedLayerIndex] : null;
      var activeRaster = selectedRaster(item);
      var opacityLocked = activeEntry && (activeEntry.type === 'redact' || activeEntry.type === 'retouch' || activeEntry.type === 'clone');
      var opacityReason = activeEntry && activeEntry.type === 'redact' ? 'Закрытие всегда непрозрачно' : activeEntry && activeEntry.type === 'clone' ? 'Штамп копирует пиксели без прозрачности' : 'Силу сглаживания меняйте настройкой кисти';
      var inspector = activeEntry ? '<div class="mss-layer-inspector"><strong>Выбранная правка</strong><label>Непрозрачность <input type="range" min="10" max="100" step="5" data-mss-layer-opacity value="' + Math.round((activeEntry.opacity == null ? 1 : activeEntry.opacity) * 100) + '"' + (opacityLocked ? ' disabled title="' + escapeHtml(opacityReason) + '"' : '') + '><output>' + Math.round((activeEntry.opacity == null ? 1 : activeEntry.opacity) * 100) + '%</output></label><div class="mss-layer-nudge" role="group" aria-label="Переместить выбранную правку"><button type="button" data-mss-layer-nudge="left" aria-label="Сдвинуть влево">←</button><button type="button" data-mss-layer-nudge="up" aria-label="Сдвинуть вверх">↑</button><button type="button" data-mss-layer-nudge="down" aria-label="Сдвинуть вниз">↓</button><button type="button" data-mss-layer-nudge="right" aria-label="Сдвинуть вправо">→</button></div><small>Шаг перемещения — 1% изображения. Каждое действие можно отменить.</small></div>' : '';
      if (activeRaster) {
        var maxWidth = Math.min(1, activeRaster.width / activeRaster.height);
        inspector = '<div class="mss-layer-inspector"><strong>Выбранное изображение</strong>' +
          '<label>Непрозрачность <input type="range" min="10" max="100" step="5" data-mss-raster-opacity value="' + Math.round(activeRaster.opacity * 100) + '"><output>' + Math.round(activeRaster.opacity * 100) + '%</output></label>' +
          '<label>Ширина <input type="range" min="3" max="' + Math.max(3, Math.floor(maxWidth * 100)) + '" step="1" data-mss-raster-scale value="' + Math.round(activeRaster.width * 100) + '"><output>' + Math.round(activeRaster.width * 100) + '%</output></label>' +
          '<div class="mss-layer-nudge" role="group" aria-label="Переместить изображение"><button type="button" data-mss-raster-nudge="left" aria-label="Сдвинуть изображение влево">←</button><button type="button" data-mss-raster-nudge="up" aria-label="Сдвинуть изображение вверх">↑</button><button type="button" data-mss-raster-nudge="down" aria-label="Сдвинуть изображение вниз">↓</button><button type="button" data-mss-raster-nudge="right" aria-label="Сдвинуть изображение вправо">→</button></div>' +
          '<small>Размер сохраняет пропорции. Стрелки двигают на 1% кадра; изменения можно отменить.</small></div>';
      }
      target.innerHTML = (rows.length || rasterRows.length ? rows.slice(0, rasterInsertAt).join('') + rasterRows.join('') + rows.slice(rasterInsertAt).join('') : '<p class="mss-layer-empty">Добавьте изображение или нарисуйте на фото.</p>') + inspector +
        '<div class="mss-layer mss-layer-base"><span class="mss-layer-swatch mss-layer-image" aria-hidden="true"></span><span class="mss-layer-name">Оригинал · защищён от удаления</span><span aria-hidden="true">⌁</span></div>';
      root.querySelector('[data-mss-add-raster]').disabled = !item || !isEligibleFile(item.file) || running || rasters.length >= MAX_RASTER_LAYERS;
    }
    function renderActions() {
      var page = root.querySelector('.mss-page');
      page.classList.toggle('is-empty', !items.length);
      page.classList.toggle('has-files', !!items.length);
      page.classList.toggle('has-batch', items.length > 1);
      page.classList.toggle('is-retouch-tool', activeTool === 'retouch');
      page.classList.toggle('is-workspace-open', !!items.length && workspaceOpen);
      page.classList.toggle('is-queue-open', !!items.length && queueOpen);
      page.classList.toggle('is-settings-open', !!items.length && settingsOpen);
      var queueVisible = !items.length || !workspaceOpen || queueOpen;
      queueToggle.hidden = !items.length || !workspaceOpen;
      queueToggle.textContent = 'Файлы · ' + items.length;
      queueToggle.setAttribute('aria-expanded', String(queueVisible));
      root.querySelector('.mss-queue').setAttribute('aria-hidden', String(!queueVisible));
      root.querySelector('.mss-queue').inert = !queueVisible;
      settingsToggle.textContent = settingsOpen ? 'Скрыть' : 'Открыть';
      settingsToggle.setAttribute('aria-expanded', String(settingsOpen));
      var expand = root.querySelector('[data-mss-expand]');
      expand.hidden = !items.length;
      expand.textContent = workspaceOpen ? 'Свернуть' : 'Развернуть';
      expand.setAttribute('aria-label', workspaceOpen ? 'Свернуть рабочую область' : 'Развернуть рабочую область');
      root.querySelector('.mss-header-add').hidden = !items.length;
      el.drop.querySelector('strong').textContent = items.length ? 'Добавить ещё' : 'Выбрать изображения';
      el.drop.setAttribute('aria-label', items.length ? 'Добавить ещё изображения. Нажмите Enter или пробел, чтобы выбрать файлы' : 'Выбрать изображения. Нажмите Enter или пробел, чтобы выбрать файлы');
      var ready = readyItems().length;
      var pending = items.filter(function (item) { return item.status !== 'ready'; }).length;
      var processing = items.filter(function (item) { return item.status === 'processing'; }).length;
      el.summary.textContent = items.length ? items.length + ' файл(ов) · готово: ' + ready + ' · осталось: ' + pending + (processing ? ' · обрабатывается: ' + processing : '') : 'Добавьте изображения для обработки.';
      root.querySelector('[data-mss-clear]').disabled = !items.length || running;
      root.querySelector('[data-mss-process-all]').disabled = !items.some(function (item) { return item.status !== 'ready' && isEligibleFile(item.file); }) || running || zipBusy;
      root.querySelector('[data-mss-process-all]').hidden = running || !items.length;
      root.querySelector('[data-mss-process-all]').textContent = items.length > 1 ? 'Обработать всё' : 'Обработать';
      root.querySelector('[data-mss-stop]').hidden = !running;
      root.querySelector('[data-mss-zip]').disabled = !ready || running || zipBusy;
      root.querySelector('[data-mss-zip]').textContent = zipBusy ? 'Собираем ZIP…' : ready ? 'Скачать готовые ' + ready + ' из ' + items.length + ' · ZIP' : 'Скачать ZIP';
      root.querySelector('[data-mss-download-one]').disabled = !selected() || selected().status !== 'ready' || running || zipBusy;
      root.querySelector('[data-mss-zoom-out]').disabled = !selected() || zoomPercent <= 100;
      root.querySelector('[data-mss-zoom-in]').disabled = !selected() || zoomPercent >= 500;
      root.querySelector('[data-mss-zoom-fit]').disabled = !selected() || zoomPercent === 100;
      root.querySelector('[data-mss-zoom-value]').textContent = zoomPercent + '%';
      root.querySelector('[data-mss-zoom-value]').title = zoomPercent === 100 ? 'Вписано в рабочую область' : 'Текущий масштаб';
    }
    function renderAll() { renderList(); renderPreview(); renderControls(); renderActions(); window.requestAnimationFrame(updateToolScroll); }

    async function addRasterFile(file) {
      var item = selected();
      if (!item || running || !(file instanceof File)) return;
      if (rasterAddsInFlight.has(item)) { setToast('Дождитесь загрузки предыдущего изображения.'); return; }
      if (item.options.rasterLayers.length >= MAX_RASTER_LAYERS) { setToast('На одном фото может быть не больше шести дополнительных изображений.'); return; }
      var allResources = Array.from(item.rasterSources.values());
      if (file.size > MAX_RASTER_FILE_BYTES || allResources.reduce(function (sum, entry) { return sum + entry.blob.size; }, 0) + file.size > MAX_RASTER_TOTAL_BYTES) {
        setToast('Слой не добавлен: файл до 12 МБ, все загруженные слои вместе до 24 МБ.'); return;
      }
      rasterAddsInFlight.add(item);
      try {
        var info = await core.inspectRasterFile(file);
        if (!items.includes(item)) return;
        if (allResources.reduce(function (sum, entry) { return sum + entry.width * entry.height; }, 0) + info.width * info.height > MAX_RASTER_TOTAL_PIXELS) {
          setToast('Слой не добавлен: все загруженные изображения вместе до 24 Мп.'); return;
        }
        var base = root.querySelector('.mss-before');
        if (selected() !== item || !base || !base.naturalWidth || !base.naturalHeight) {
          setToast('Дождитесь загрузки исходного фото и повторите добавление слоя.'); return;
        }
        var url = URL.createObjectURL(file);
        var image = new Image();
        try {
          await new Promise(function (resolve, reject) {
            image.onload = resolve;
            image.onerror = reject;
            image.src = url;
          });
        } catch (_) { URL.revokeObjectURL(url); setToast('Не удалось открыть дополнительное изображение.'); return; }
        if (!items.includes(item) || selected() !== item) { URL.revokeObjectURL(url); return; }
        var scale = Math.min(base.naturalWidth * 0.45 / info.width, base.naturalHeight * 0.45 / info.height);
        var width = info.width * scale / base.naturalWidth;
        var height = info.height * scale / base.naturalHeight;
        allResources = Array.from(item.rasterSources.values());
        if (running || item.options.rasterLayers.length >= MAX_RASTER_LAYERS ||
            file.size > MAX_RASTER_FILE_BYTES || allResources.reduce(function (sum, entry) { return sum + entry.blob.size; }, 0) + file.size > MAX_RASTER_TOTAL_BYTES ||
            allResources.reduce(function (sum, entry) { return sum + entry.width * entry.height; }, 0) + info.width * info.height > MAX_RASTER_TOTAL_PIXELS) {
          URL.revokeObjectURL(url);
          setToast('Слой не добавлен: изменились состояние редактора или лимиты.');
          return;
        }
        if (Math.min(width, height) < 0.01) {
          URL.revokeObjectURL(url);
          setToast('Слой слишком узкий для редактора. Используйте изображение с менее вытянутыми пропорциями.');
          return;
        }
        var id = nextLayerId++;
        remember(item);
        item.rasterSources.set(id, { blob: file, url: url, image: image, width: info.width, height: info.height, name: cleanName(file.name) });
        item.options.rasterLayers.push({ id: id, x: (1 - width) / 2, y: (1 - height) / 2, width: width, height: height, opacity: 1, visible: true });
        selectedRasterId = id;
        selectedLayerIndex = -1;
        activeTool = 'select';
        splitPercent = 0;
        markDirty(item);
        renderAll();
        setToast('Изображение добавлено. Перетащите его инструментом «Выбор» или используйте стрелки справа.');
      } catch (error) { setToast(messageForError(error)); }
      finally { rasterAddsInFlight.delete(item); }
    }

    function releaseRasterSources(item) {
      if (!item || !item.rasterSources) return;
      item.rasterSources.forEach(function (source) { revokeAfterRender(source.url); });
      item.rasterSources.clear();
    }
    function pruneRasterSources(item) {
      if (!item || !item.rasterSources) return;
      var retained = new Set();
      [item.options].concat(item.history, item.future).forEach(function (options) {
        (options.rasterLayers || []).forEach(function (entry) { retained.add(entry.id); });
      });
      item.rasterSources.forEach(function (source, id) {
        if (retained.has(id)) return;
        revokeAfterRender(source.url);
        item.rasterSources.delete(id);
      });
    }

    async function makeThumbnail(item) {
      if (!item.originalUrl || item.file.size > MAX_INPUT_BYTES || item.file.size > THUMB_MAX_BYTES || typeof createImageBitmap !== 'function') return;
      var bitmap;
      try {
        bitmap = await createImageBitmap(item.file, { resizeWidth: 128, resizeQuality: 'medium' });
        if (!items.includes(item)) return;
        var canvas = document.createElement('canvas');
        canvas.width = 128;
        canvas.height = 80;
        var scale = Math.min(canvas.width / bitmap.width, canvas.height / bitmap.height);
        var width = Math.max(1, Math.round(bitmap.width * scale));
        var height = Math.max(1, Math.round(bitmap.height * scale));
        canvas.getContext('2d').drawImage(bitmap, Math.floor((canvas.width - width) / 2), Math.floor((canvas.height - height) / 2), width, height);
        var blob = await new Promise(function (resolve) { canvas.toBlob(resolve, 'image/webp', 0.65); });
        if (!blob || !items.includes(item)) return;
        item.thumbUrl = URL.createObjectURL(blob);
        renderList();
      } catch (_) { /* Core will show a useful decode error on processing. */ }
      finally { if (bitmap && typeof bitmap.close === 'function') bitmap.close(); }
    }

    function addFiles(fileList) {
      var files = Array.from(fileList || []).filter(function (file) { return file instanceof File; });
      if (!files.length) return;
      var firstNew = null;
      files.forEach(function (file) {
        var supported = isEligibleFile(file);
        var errorCode = !isSupportedFile(file) ? 'UNSUPPORTED_FORMAT' : !file.size ? 'INVALID_FILE' : 'IMAGE_TOO_LARGE';
        var item = {
          id: nextId++, file: file, options: defaultOptions(), status: supported ? 'pending' : 'error',
          error: supported ? '' : messageForError({ code: errorCode }),
          originalUrl: supported ? URL.createObjectURL(file) : null, thumbUrl: null,
          rasterSources: new Map(),
          result: null, resultUrl: null, controller: null, stage: '',
          history: [], future: [], editingSlider: null, cropMode: false, cropDraft: null, drawingDraft: null, cloneSource: null
        };
        items.push(item);
        if (firstNew == null) firstNew = item.id;
        if (supported) thumbnailChain = thumbnailChain.then(function () { return makeThumbnail(item); });
      });
      selectedId = firstNew;
      selectedLayerIndex = -1;
      selectedRasterId = null;
      // On narrow screens the queue overlays the canvas. Start image-first;
      // the visible Files button still opens the queue on demand.
      queueOpen = files.length > 1 && !window.matchMedia('(max-width: 760px)').matches;
      workspaceOpen = true;
      settingsOpen = false;
      zoomPercent = 100;
      panX = 0; panY = 0; splitPercent = 0;
      renderAll();
      // The visible queue and persistent processing actions already confirm
      // this operation; an add-file toast would cover controls on small screens.
      setToast('');
    }

    async function processIds(ids) {
      if (running || zipBusy) return;
      running = true;
      stopRequested = false;
      renderAll();
      for (var index = 0; index < ids.length; index++) {
        if (stopRequested) break;
        let item = items.find(function (entry) { return entry.id === ids[index]; });
        if (!item || !isEligibleFile(item.file) || item.status === 'ready') continue;
        item.controller = new AbortController();
        item.status = 'processing';
        item.stage = 'decode';
        item.error = '';
        renderAll();
        try {
          var result = await core.processImageFile(item.file, Object.assign({}, item.options, {
            annotations: item.options.annotations.filter(function (entry) { return entry.visible !== false; }),
            rasterLayers: item.options.rasterLayers.filter(function (entry) { return entry.visible !== false; }).map(function (entry) {
              var source = item.rasterSources.get(entry.id);
              if (!source) throw Object.assign(new Error('Missing raster layer'), { code: 'INVALID_OPTIONS' });
              return { blob: source.blob, x: entry.x, y: entry.y, width: entry.width, height: entry.height, opacity: entry.opacity };
            }),
            maxBytes: MAX_BYTES,
            targetBytes: TARGET_BYTES,
            signal: item.controller.signal,
            onProgress: function (progress) {
              if (!items.includes(item)) return;
              item.stage = progress && progress.stage || 'encode';
              renderList();
              renderActions();
            }
          }));
          if (!items.includes(item)) continue;
          if (!result || !(result.blob instanceof Blob) || result.blob.size > MAX_BYTES || result.bytes > MAX_BYTES) {
            throw Object.assign(new Error('Oversized output'), { code: 'SIZE_LIMIT_UNREACHABLE' });
          }
          releaseResult(item);
          item.result = result;
          item.resultUrl = URL.createObjectURL(result.blob);
          item.status = 'ready';
          item.stage = 'done';
        } catch (error) {
          if (!items.includes(item)) continue;
          releaseResult(item);
          item.status = error && error.name === 'AbortError' ? 'pending' : 'error';
          item.error = error && error.name === 'AbortError' ? '' : messageForError(error);
          item.stage = '';
        } finally {
          item.controller = null;
          renderAll();
        }
      }
      running = false;
      renderAll();
      // On short phones the same Stamp limitation is also in the inspector.
      // After processing, return that scroll pane to its top so the honest
      // limitation is immediately readable, while every control stays below.
      if (settingsOpen && activeTool === 'clone' && window.matchMedia('(max-width: 390px) and (max-height: 700px)').matches && selected() && selected().status === 'ready') {
        root.querySelector('.mss-controls').scrollTop = 0;
      }
      setToast(stopRequested ? 'Обработка остановлена. Готовые файлы сохранены в очереди.' : '');
    }

    async function downloadZip() {
      var ready = readyItems();
      if (!ready.length || zipBusy || running) return;
      zipBusy = true;
      renderActions();
      try {
        var used = new Set();
        var entries = ready.map(function (item) { return { name: outputName(item, used), blob: item.result.blob }; });
        var zip = await createZip(entries, function (done, total) { el.summary.textContent = 'Собираем ZIP: ' + done + ' из ' + total; });
        var date = new Date();
        var label = date.getFullYear() + '-' + String(date.getMonth() + 1).padStart(2, '0') + '-' + String(date.getDate()).padStart(2, '0');
        triggerDownload(zip, 'GOD-screenshots-' + label + '.zip');
        setToast('ZIP готов. В архиве ' + ready.length + ' изображений, каждое до 1,5 МБ.');
      } catch (error) {
        setToast(error && error.message === 'ZIP_SIZE_LIMIT' ? 'Архив слишком большой для ZIP. Скачайте файлы по отдельности.' : 'Не удалось собрать ZIP. Готовые файлы можно скачать по одному.');
      } finally { zipBusy = false; renderActions(); }
    }

    function removeItem(id) {
      var index = items.findIndex(function (item) { return item.id === id; });
      if (index < 0) return;
      var item = items[index];
      if (item.controller) item.controller.abort();
      releaseResult(item);
      revokeAfterRender(item.originalUrl);
      revokeAfterRender(item.thumbUrl);
      releaseRasterSources(item);
      items.splice(index, 1);
      if (selectedId === id) {
        selectedId = items[Math.min(index, items.length - 1)] ? items[Math.min(index, items.length - 1)].id : null;
        // A successor file has its own annotation array. Never carry the
        // removed file's selected array index into that unrelated document.
        selectedLayerIndex = -1;
        selectedRasterId = null;
      }
      renderAll();
    }

    function clearItems() {
      items.forEach(function (item) {
        if (item.controller) item.controller.abort();
        releaseResult(item);
        revokeAfterRender(item.originalUrl);
        revokeAfterRender(item.thumbUrl);
        releaseRasterSources(item);
      });
      items = [];
      selectedId = null;
      selectedLayerIndex = -1;
      selectedRasterId = null;
      workspaceOpen = false;
      queueOpen = false;
      settingsOpen = false;
      zoomPercent = 100;
      panX = 0; panY = 0; splitPercent = 0;
      renderAll();
      el.drop.focus();
    }

    root.addEventListener('click', function (event) {
      var button = event.target.closest('button');
      if (button && root.contains(button)) {
        if (button.hasAttribute('data-mss-add')) el.file.click();
        else if (button.hasAttribute('data-mss-add-raster')) root.querySelector('[data-mss-raster-input]').click();
        else if (button.hasAttribute('data-mss-settings-toggle')) { settingsOpen = !settingsOpen; renderActions(); window.requestAnimationFrame(syncPreviewGeometry); settingsToggle.focus(); }
        else if (button.hasAttribute('data-mss-queue-toggle')) { queueOpen = !queueOpen; renderActions(); queueToggle.focus(); }
        else if (button.hasAttribute('data-mss-tools-prev') || button.hasAttribute('data-mss-tools-next')) {
          toolRail.scrollLeft += (button.hasAttribute('data-mss-tools-next') ? 1 : -1) * Math.max(68, toolRail.clientWidth - 68);
          window.requestAnimationFrame(updateToolScroll);
          button.focus();
        }
        else if (button.hasAttribute('data-mss-expand')) { workspaceOpen = !workspaceOpen; if (!workspaceOpen) queueOpen = false; renderActions(); window.requestAnimationFrame(syncPreviewGeometry); button.focus(); }
        else if (button.hasAttribute('data-mss-clear')) clearItems();
        else if (button.hasAttribute('data-mss-select')) { selectedId = Number(button.dataset.mssSelect); selectedLayerIndex = -1; selectedRasterId = null; zoomPercent = 100; panX = 0; panY = 0; splitPercent = 0; renderAll(); root.querySelector('[data-mss-select="' + selectedId + '"]').focus(); }
        else if (button.hasAttribute('data-mss-layer-select')) { selectedLayerIndex = Number(button.dataset.mssLayerSelect); selectedRasterId = null; renderLayers(selected()); syncPreviewGeometry(); root.querySelector('[data-mss-layer-select="' + selectedLayerIndex + '"]').focus(); }
        else if (button.hasAttribute('data-mss-raster-select')) { selectedRasterId = Number(button.dataset.mssRasterSelect); selectedLayerIndex = -1; renderLayers(selected()); syncPreviewGeometry(); root.querySelector('[data-mss-raster-select="' + selectedRasterId + '"]').focus(); }
        else if (button.hasAttribute('data-mss-raster-visible') || button.hasAttribute('data-mss-raster-remove') || button.hasAttribute('data-mss-raster-up')) {
          var rasterItem = selected();
          var rasterId = Number(button.dataset.mssRasterVisible || button.dataset.mssRasterRemove || button.dataset.mssRasterUp);
          var rasterIndex = rasterItem ? rasterItem.options.rasterLayers.findIndex(function (entry) { return entry.id === rasterId; }) : -1;
          if (rasterItem && !running && rasterIndex >= 0) {
            if (button.hasAttribute('data-mss-raster-up') && rasterIndex === rasterItem.options.rasterLayers.length - 1) return;
            remember(rasterItem);
            if (button.hasAttribute('data-mss-raster-visible')) rasterItem.options.rasterLayers[rasterIndex].visible = rasterItem.options.rasterLayers[rasterIndex].visible === false;
            else if (button.hasAttribute('data-mss-raster-remove')) { rasterItem.options.rasterLayers.splice(rasterIndex, 1); if (selectedRasterId === rasterId) selectedRasterId = null; }
            else {
              var movedRaster = rasterItem.options.rasterLayers[rasterIndex];
              rasterItem.options.rasterLayers[rasterIndex] = rasterItem.options.rasterLayers[rasterIndex + 1];
              rasterItem.options.rasterLayers[rasterIndex + 1] = movedRaster;
            }
            markDirty(rasterItem); renderAll();
          }
        }
        else if (button.hasAttribute('data-mss-raster-nudge')) {
          var moveItem = selected();
          var moveRaster = selectedRaster(moveItem);
          if (moveRaster && !running) {
            var moveDirection = button.dataset.mssRasterNudge;
            var newX = Math.max(0, Math.min(1 - moveRaster.width, moveRaster.x + (moveDirection === 'left' ? -0.01 : moveDirection === 'right' ? 0.01 : 0)));
            var newY = Math.max(0, Math.min(1 - moveRaster.height, moveRaster.y + (moveDirection === 'up' ? -0.01 : moveDirection === 'down' ? 0.01 : 0)));
            if (newX !== moveRaster.x || newY !== moveRaster.y) {
              remember(moveItem);
              moveRaster.x = newX; moveRaster.y = newY;
              markDirty(moveItem); renderAll();
            }
          }
        }
        else if (button.hasAttribute('data-mss-layer-visible') || button.hasAttribute('data-mss-layer-remove') || button.hasAttribute('data-mss-layer-up')) {
          var layerItem = selected();
          var layerIndex = Number(button.dataset.mssLayerVisible || button.dataset.mssLayerRemove || button.dataset.mssLayerUp);
          if (layerItem && !running && layerItem.options.annotations[layerIndex]) {
            remember(layerItem);
            if (button.hasAttribute('data-mss-layer-visible')) layerItem.options.annotations[layerIndex].visible = layerItem.options.annotations[layerIndex].visible === false;
            else if (button.hasAttribute('data-mss-layer-remove')) { layerItem.options.annotations.splice(layerIndex, 1); selectedLayerIndex = -1; }
            else if (nextVectorIndex(layerItem.options.annotations, layerIndex) >= 0) {
              var nextIndex = nextVectorIndex(layerItem.options.annotations, layerIndex);
              var tmpLayer = layerItem.options.annotations[nextIndex];
              layerItem.options.annotations[nextIndex] = layerItem.options.annotations[layerIndex];
              layerItem.options.annotations[layerIndex] = tmpLayer;
              selectedLayerIndex = nextIndex;
            }
            markDirty(layerItem); renderAll();
          }
        }
        else if (button.hasAttribute('data-mss-layer-nudge')) {
          var nudgeItem = selected();
          var nudgeEntry = nudgeItem && nudgeItem.options.annotations[selectedLayerIndex];
          if (nudgeEntry && !running) {
            var direction = button.dataset.mssLayerNudge;
            var dx = direction === 'left' ? -0.01 : direction === 'right' ? 0.01 : 0;
            var dy = direction === 'up' ? -0.01 : direction === 'down' ? 0.01 : 0;
            var xs = nudgeEntry.points.map(function (point) { return point.x; });
            var ys = nudgeEntry.points.map(function (point) { return point.y; });
            dx = Math.max(-Math.min.apply(null, xs), Math.min(1 - Math.max.apply(null, xs), dx));
            dy = Math.max(-Math.min.apply(null, ys), Math.min(1 - Math.max.apply(null, ys), dy));
            if (dx || dy) {
              remember(nudgeItem);
              nudgeEntry.points.forEach(function (point) { point.x += dx; point.y += dy; });
              markDirty(nudgeItem); renderAll();
            }
          }
        }
        else if (button.hasAttribute('data-mss-remove')) { removeItem(Number(button.dataset.mssRemove)); (selected() ? root.querySelector('[data-mss-select="' + selectedId + '"]') : el.drop).focus(); }
        else if (button.hasAttribute('data-mss-preset')) { var presetItem = selected(); if (presetItem && !running && presetItem.options.preset !== button.dataset.mssPreset) { remember(presetItem); presetItem.options.preset = button.dataset.mssPreset; markDirty(presetItem); renderAll(); root.querySelector('[data-mss-preset="' + presetItem.options.preset + '"]').focus(); } }
        else if (button.hasAttribute('data-mss-undo')) undo(selected());
        else if (button.hasAttribute('data-mss-redo')) redo(selected());
        else if (button.hasAttribute('data-mss-clone-pick')) {
          var pickItem = selected();
          if (pickItem && activeTool === 'clone' && !running) {
            if (cloneSourceOverLimit(root.querySelector('[data-mss-compare-art]'))) { setToast(CLONE_SOURCE_LIMIT_TEXT); return; }
            clonePickMode = !clonePickMode;
            if (pickItem.status === 'ready') { markDirty(pickItem); renderList(); renderPreview(); renderActions(); }
            renderControls();
            setToast(clonePickMode ? 'Нажмите на чистый участок фото. Затем рисуйте штампом по дефекту.' : 'Выбор источника отменён.');
          }
        }
        else if (button.hasAttribute('data-mss-tool')) {
          var toolItem = selected();
          if (toolItem && !running) {
            var earlyRetouchLimit = button.dataset.mssTool === 'retouch' &&
              retouchSourceOverLimit(root.querySelector('[data-mss-compare-art]'));
            var earlyCloneLimit = button.dataset.mssTool === 'clone' &&
              cloneSourceOverLimit(root.querySelector('[data-mss-compare-art]'));
            activeTool = button.dataset.mssTool;
            clonePickMode = activeTool === 'clone' && !toolItem.cloneSource;
            if (activeTool === 'text' || activeTool === 'retouch' || activeTool === 'clone') settingsOpen = true;
            toolItem.cropMode = false;
            toolItem.cropDraft = null;
            if (activeTool !== 'hand') splitPercent = 0;
            if (activeTool !== 'hand' && toolItem.status === 'ready') markDirty(toolItem);
            renderList(); renderPreview(); renderControls(); renderActions();
            if (earlyRetouchLimit) showRetouchSourceLimit();
            if (earlyCloneLimit) setToast(CLONE_SOURCE_LIMIT_TEXT);
            root.querySelector('[data-mss-tool="' + activeTool + '"]').focus();
          }
        }
        else if (button.hasAttribute('data-mss-reset')) { var resetItem = selected(); if (resetItem && !running) { remember(resetItem); resetItem.options = defaultOptions(); resetItem.cloneSource = null; clonePickMode = activeTool === 'clone'; selectedLayerIndex = -1; selectedRasterId = null; resetItem.cropMode = false; resetItem.cropDraft = null; markDirty(resetItem); renderAll(); root.querySelector('[data-mss-reset]').focus(); } }
        else if (button.hasAttribute('data-mss-rotate-left') || button.hasAttribute('data-mss-rotate-right')) { var turnItem = selected(); if (turnItem && !running) { remember(turnItem); turnItem.options.rotation = (turnItem.options.rotation + (button.hasAttribute('data-mss-rotate-right') ? 90 : 270)) % 360; turnItem.cropMode = false; turnItem.cropDraft = null; markDirty(turnItem); renderAll(); } }
        else if (button.hasAttribute('data-mss-crop')) { var cropItem = selected(); if (cropItem && !running) { cropItem.cropMode = !cropItem.cropMode; cropItem.cropDraft = null; if (cropItem.cropMode && cropItem.status === 'ready') markDirty(cropItem); zoomPercent = 100; panX = 0; panY = 0; splitPercent = 0; renderAll(); } }
        else if (button.hasAttribute('data-mss-crop-clear')) { var unCropItem = selected(); if (unCropItem && unCropItem.options.crop && !running) { remember(unCropItem); unCropItem.options.crop = null; unCropItem.cropMode = false; markDirty(unCropItem); renderAll(); } }
        else if (button.hasAttribute('data-mss-apply-all')) { var source = selected(); if (source && !running) { items.forEach(function (item) { if (item !== source && isEligibleFile(item.file)) { remember(item); ['preset', 'brightness', 'contrast', 'saturation', 'smoothing', 'outputFormat'].forEach(function (key) { item.options[key] = source.options[key]; }); markDirty(item); } }); renderAll(); root.querySelector('[data-mss-apply-all]').focus(); setToast('Фильтр и формат применены ко всей очереди. Кадрирование и поворот — только у выбранного файла.'); } }
        else if (button.hasAttribute('data-mss-process-one')) { var one = selected(); if (one) processIds([one.id]); }
        else if (button.hasAttribute('data-mss-process-all')) processIds(items.map(function (item) { return item.id; }));
        else if (button.hasAttribute('data-mss-stop')) { stopRequested = true; items.forEach(function (item) { if (item.controller) item.controller.abort(); }); }
        else if (button.hasAttribute('data-mss-zip')) downloadZip();
        else if (button.hasAttribute('data-mss-download-one')) { var current = selected(); if (current && current.result && current.result.bytes <= MAX_BYTES) triggerDownload(current.result.blob, outputName(current, new Set())); }
        else if (button.hasAttribute('data-mss-zoom-in') || button.hasAttribute('data-mss-zoom-out') || button.hasAttribute('data-mss-zoom-fit')) {
          if (button.hasAttribute('data-mss-zoom-fit')) { panX = 0; panY = 0; }
          zoomTo(button.hasAttribute('data-mss-zoom-fit') ? 100 : zoomPercent + (button.hasAttribute('data-mss-zoom-in') ? 25 : -25));
          applyView();
          button.focus();
        }
        return;
      }
      if (event.target.closest('[data-mss-drop]')) el.file.click();
    });
    root.addEventListener('keydown', function (event) {
      if (event.target === el.drop && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); el.file.click(); }
      if (event.key === 'Escape' && queueOpen) { event.preventDefault(); queueOpen = false; renderActions(); queueToggle.focus(); }
      else if (event.key === 'Escape' && settingsOpen) { event.preventDefault(); settingsOpen = false; renderActions(); settingsToggle.focus(); }
      else if (event.key === 'Escape' && workspaceOpen) { event.preventDefault(); workspaceOpen = false; renderActions(); root.querySelector('[data-mss-expand]').focus(); }
    });
    root.addEventListener('pointerdown', function (event) {
      var art = event.target.closest('[data-mss-compare-art]');
      if (!art || event.pointerType !== 'touch' && event.button !== 0 || running) return;
      var item = selected();
      if (!item || !isEligibleFile(item.file)) return;
      if (event.pointerType === 'touch') {
        touchPoints.set(event.pointerId, { x: event.clientX, y: event.clientY });
        if (touchPoints.size === 2) {
          if (cancelActivePointer) cancelActivePointer();
          var fingers = Array.from(touchPoints.entries());
          var first = fingers[0][1];
          var second = fingers[1][1];
          var center = art.getBoundingClientRect();
          pinchGesture = {
            art: art, ids: [fingers[0][0], fingers[1][0]],
            distance: Math.max(24, Math.hypot(first.x - second.x, first.y - second.y)),
            zoom: zoomPercent, panX: panX, panY: panY,
            x: (first.x + second.x) / 2 - center.left - art.clientWidth / 2,
            y: (first.y + second.y) / 2 - center.top - art.clientHeight / 2
          };
          art.setPointerCapture(event.pointerId);
          event.preventDefault();
          return;
        }
        if (pinchGesture || touchPoints.size > 2) {
          art.setPointerCapture(event.pointerId);
          event.preventDefault();
          return;
        }
      }
      if (activePointerId !== null) return;
      if (activeTool === 'retouch' && !item.cropMode && !spaceHeld && retouchSourceOverLimit(art)) {
        showRetouchSourceLimit();
        return;
      }
      if (activeTool === 'clone' && !item.cropMode && !spaceHeld && cloneSourceOverLimit(art)) {
        setToast(CLONE_SOURCE_LIMIT_TEXT);
        return;
      }
      var startX = event.clientX;
      var startY = event.clientY;
      var initialPanX = panX;
      var initialPanY = panY;
      var panMode = spaceHeld || activeTool === 'hand' && !item.cropMode;
      var startDisplay = item.cropMode ? displayPointAt(event, art, item) : null;
      var startSource = !panMode && !item.cropMode ? sourcePointAt(event, art, item) : null;
      if (!panMode && !(item.cropMode ? startDisplay : startSource)) return;
      if (activeTool === 'clone' && !panMode && !item.cropMode) {
        if (item.status === 'ready') {
          markDirty(item);
          var comparison = art.closest('.mss-compare');
          var afterImage = art.querySelector('.mss-after');
          if (comparison) {
            comparison.classList.remove('is-result-ready', 'is-crop-result');
            comparison.style.setProperty('--mss-after-rotation', item.options.rotation + 'deg');
          }
          if (afterImage) {
            afterImage.src = item.originalUrl;
            afterImage.style.filter = filterCss(item);
            afterImage.alt = 'Редактируемый предпросмотр: ' + item.file.name;
          }
          renderList(); renderControls(); renderActions();
        }
        if (clonePickMode || event.altKey || !item.cloneSource) {
          item.cloneSource = { x: startSource.x, y: startSource.y };
          clonePickMode = false;
          splitPercent = 0;
          renderControls();
          drawAnnotationPreview(art, item);
          setToast('Источник выбран. Проведите по участку, который хотите исправить.');
          if (event.pointerType === 'touch') art.setPointerCapture(event.pointerId);
          event.preventDefault();
          return;
        }
      }
      var deferredTap = null;
      var selectedDrag = null;
      var rasterDrag = null;
      var readyAtDragStart = item.status === 'ready';
      var liveDragView = false;
      function enterLiveDragView() {
        if (!readyAtDragStart || liveDragView) return;
        liveDragView = true;
        item.status = 'pending';
        var comparison = art.closest('.mss-compare');
        var afterImage = art.querySelector('.mss-after');
        if (comparison) {
          comparison.classList.remove('is-result-ready', 'is-crop-result');
          comparison.style.setProperty('--mss-after-rotation', item.options.rotation + 'deg');
        }
        if (afterImage) {
          afterImage.src = item.originalUrl;
          afterImage.style.filter = filterCss(item);
          afterImage.alt = 'Редактируемый предпросмотр: ' + item.file.name;
        }
      }
      function restoreReadyDragView() {
        if (!liveDragView) return;
        liveDragView = false;
        item.status = 'ready';
        var comparison = art.closest('.mss-compare');
        var afterImage = art.querySelector('.mss-after');
        if (comparison) {
          comparison.classList.add('is-result-ready');
          if (item.options.crop) comparison.classList.add('is-crop-result');
          comparison.style.setProperty('--mss-after-rotation', '0deg');
        }
        if (afterImage) {
          afterImage.src = item.resultUrl;
          afterImage.style.filter = '';
          afterImage.alt = 'Результат: ' + item.file.name;
        }
        drawAnnotationPreview(art, item);
      }
      if (activeTool === 'select' && !item.cropMode && !panMode) {
        var hitIndex = annotationAt(item, startSource, art);
        if (hitIndex >= 0) {
          selectedLayerIndex = hitIndex;
          selectedRasterId = null;
          selectedDrag = {
            entry: item.options.annotations[hitIndex],
            original: copyOptions(item.options),
            points: item.options.annotations[hitIndex].points.map(function (point) { return { x: point.x, y: point.y }; }),
            moved: false
          };
        } else {
          var rasterIndex = rasterAt(item, startSource);
          if (rasterIndex < 0) { setToast('Нажмите на пометку или дополнительное изображение. Для всего фото выберите «Рука».'); return; }
          var rasterEntry = item.options.rasterLayers[rasterIndex];
          selectedRasterId = rasterEntry.id;
          selectedLayerIndex = -1;
          rasterDrag = { entry: rasterEntry, original: copyOptions(item.options), x: rasterEntry.x, y: rasterEntry.y, moved: false };
        }
        renderLayers(item);
        drawAnnotationPreview(art, item);
      }
      if (activeTool === 'erase' && !item.cropMode && !panMode) {
        var erasedIndex = annotationAt(item, startSource, art);
        if (erasedIndex < 0) { setToast('Нажмите на пометку или мазок сглаживания.'); return; }
        if (event.pointerType === 'touch') deferredTap = { type: 'erase', index: erasedIndex };
        else {
          remember(item);
          item.options.annotations.splice(erasedIndex, 1);
          selectedLayerIndex = -1;
          markDirty(item);
          renderAll();
          return;
        }
      }
      if (!panMode && !item.cropMode && !deferredTap && !selectedDrag && !rasterDrag) {
        if (item.options.annotations.length >= 160) { setToast('Достигнут предел пометок. Удалите лишние ластиком.'); return; }
        if (activeTool === 'clone' && item.options.annotations.filter(function (entry) { return entry.type === 'clone'; }).length >= 24) {
          setToast(messageForError({ code: 'CLONE_LIMIT' })); return;
        }
        var visible = displayedBounds(art, item.options.rotation);
        if (activeTool === 'text') {
          if (!drawText.trim()) { setToast('Введите текст надписи в настройках справа.'); root.querySelector('[data-mss-draw-text]').focus(); return; }
          if (event.pointerType === 'touch') deferredTap = { type: 'text', point: startSource };
          else {
            remember(item);
            item.options.annotations.push({
              type: 'text', color: drawColor, opacity: drawOpacity / 100,
              width: Math.max(0.0002, Math.min(0.08, drawSize / (Math.min(visible.width, visible.height) * zoomPercent / 100))),
              points: [startSource], text: drawText.trim()
            });
            selectedLayerIndex = item.options.annotations.length - 1;
            selectedRasterId = null;
            splitPercent = 0;
            markDirty(item);
            renderAll();
            return;
          }
        }
        if (!deferredTap) item.drawingDraft = {
          type: activeTool,
          color: drawColor,
          opacity: activeTool === 'clone' ? 1 : drawOpacity / 100,
          width: Math.max(0.0002, Math.min(activeTool === 'retouch' || activeTool === 'clone' ? 0.5 : 0.08, (activeTool === 'retouch' ? retouchSize : activeTool === 'clone' ? cloneSize : drawSize) / (Math.min(visible.width, visible.height) * zoomPercent / 100))),
          strength: activeTool === 'retouch' ? retouchStrength : 0,
          source: activeTool === 'clone' ? Object.assign({}, item.cloneSource) : null,
          points: activeTool === 'stroke' || activeTool === 'retouch' || activeTool === 'clone' ? [startSource] : [startSource, startSource]
        };
        splitPercent = 0;
        var comparison = root.querySelector('[data-mss-compare]');
        if (comparison) comparison.style.setProperty('--mss-split', '0%');
        var splitSlider = root.querySelector('[data-mss-compare-range]');
        if (splitSlider) splitSlider.value = '0';
        var splitOutput = root.querySelector('[data-mss-compare-value]');
        if (splitOutput) splitOutput.textContent = '0%';
        if (!deferredTap) drawAnnotationPreview(art, item);
      }
      function move(pointerEvent) {
        if (pointerEvent.pointerId !== event.pointerId) return;
        if (panMode) {
          panX = initialPanX + pointerEvent.clientX - startX;
          panY = initialPanY + pointerEvent.clientY - startY;
          art.classList.add('is-dragging');
          applyView();
        } else if (item.cropMode) {
          var endDisplay = displayPointAt(pointerEvent, art, item);
          if (!endDisplay) return;
          var displayCrop = {
            x: Math.min(startDisplay.x, endDisplay.x), y: Math.min(startDisplay.y, endDisplay.y),
            width: Math.abs(endDisplay.x - startDisplay.x), height: Math.abs(endDisplay.y - startDisplay.y)
          };
          item.cropDraft = sourceCropFromDisplay(displayCrop, item.options.rotation);
          syncPreviewGeometry();
        } else if (selectedDrag) {
          var position = sourcePointAt(pointerEvent, art, item);
          if (!position) return;
          var xs = selectedDrag.points.map(function (point) { return point.x; });
          var ys = selectedDrag.points.map(function (point) { return point.y; });
          var dx = Math.max(-Math.min.apply(null, xs), Math.min(1 - Math.max.apply(null, xs), position.x - startSource.x));
          var dy = Math.max(-Math.min.apply(null, ys), Math.min(1 - Math.max.apply(null, ys), position.y - startSource.y));
          selectedDrag.entry.points = selectedDrag.points.map(function (point) { return { x: point.x + dx, y: point.y + dy }; });
          selectedDrag.moved = Math.abs(dx) + Math.abs(dy) > 0.0001;
          if (selectedDrag.moved) enterLiveDragView();
          drawAnnotationPreview(art, item);
        } else if (rasterDrag) {
          var rasterPosition = sourcePointAt(pointerEvent, art, item);
          if (!rasterPosition) return;
          rasterDrag.entry.x = Math.max(0, Math.min(1 - rasterDrag.entry.width, rasterDrag.x + rasterPosition.x - startSource.x));
          rasterDrag.entry.y = Math.max(0, Math.min(1 - rasterDrag.entry.height, rasterDrag.y + rasterPosition.y - startSource.y));
          rasterDrag.moved = Math.abs(rasterDrag.entry.x - rasterDrag.x) + Math.abs(rasterDrag.entry.y - rasterDrag.y) > 0.0001;
          if (rasterDrag.moved) enterLiveDragView();
          drawAnnotationPreview(art, item);
        } else if (!deferredTap) {
          var point = sourcePointAt(pointerEvent, art, item);
          if (!point || !item.drawingDraft) return;
          if (activeTool === 'stroke' || activeTool === 'retouch' || activeTool === 'clone') {
            var points = item.drawingDraft.points;
            var last = points[points.length - 1];
            if (points.length < 768 && Math.hypot(point.x - last.x, point.y - last.y) >= 0.0005) points.push(point);
          } else item.drawingDraft.points[1] = point;
          if (activeTool === 'retouch' || activeTool === 'clone') queueRetouchPreview(art, item);
          else drawAnnotationPreview(art, item);
        }
      }
      function releaseDrag() {
        activePointerId = null;
        cancelActivePointer = null;
        art.removeEventListener('pointermove', move);
        art.removeEventListener('pointerup', finish);
        art.removeEventListener('pointercancel', finish);
        if (retouchPreviewFrame) { window.cancelAnimationFrame(retouchPreviewFrame); retouchPreviewFrame = 0; }
        art.classList.remove('is-dragging');
      }
      function cancelDrag() {
        if (activePointerId !== event.pointerId) return;
        releaseDrag();
        if (selectedDrag) selectedDrag.entry.points = selectedDrag.points;
        if (rasterDrag) { rasterDrag.entry.x = rasterDrag.x; rasterDrag.entry.y = rasterDrag.y; }
        restoreReadyDragView();
        item.cropDraft = null;
        item.drawingDraft = null;
        syncPreviewGeometry();
      }
      function finish(pointerEvent) {
        if (pointerEvent.pointerId !== event.pointerId) return;
        releaseDrag();
        if (pointerEvent.type === 'pointercancel') {
          if (selectedDrag) selectedDrag.entry.points = selectedDrag.points;
          if (rasterDrag) { rasterDrag.entry.x = rasterDrag.x; rasterDrag.entry.y = rasterDrag.y; }
          restoreReadyDragView();
          item.cropDraft = null;
          item.drawingDraft = null;
          syncPreviewGeometry();
          return;
        }
        move(pointerEvent);
        if (panMode) return;
        if (selectedDrag) {
          if (selectedDrag.moved) {
            item.history.push(selectedDrag.original);
            if (item.history.length > 20) item.history.shift();
            item.future.length = 0;
            markDirty(item);
            renderAll();
          } else { restoreReadyDragView(); renderLayers(item); }
          return;
        }
        if (rasterDrag) {
          if (rasterDrag.moved) {
            item.history.push(rasterDrag.original);
            if (item.history.length > 20) item.history.shift();
            item.future.length = 0;
            markDirty(item);
            renderAll();
          } else { restoreReadyDragView(); renderLayers(item); }
          return;
        }
        if (deferredTap) {
          if (deferredTap.type === 'erase') {
            remember(item);
            item.options.annotations.splice(deferredTap.index, 1);
            selectedLayerIndex = -1;
          } else {
            var textBounds = displayedBounds(art, item.options.rotation);
            remember(item);
            item.options.annotations.push({
              type: 'text', color: drawColor, opacity: drawOpacity / 100,
              width: Math.max(0.0002, Math.min(0.08, drawSize / (Math.min(textBounds.width, textBounds.height) * zoomPercent / 100))),
              points: [deferredTap.point], text: drawText.trim()
            });
            selectedLayerIndex = item.options.annotations.length - 1;
            selectedRasterId = null;
          }
          splitPercent = 0;
          markDirty(item);
          renderAll();
          return;
        }
        if (item.cropMode) {
          if (!item.cropDraft || item.cropDraft.width < 0.05 || item.cropDraft.height < 0.05) {
            item.cropDraft = null; syncPreviewGeometry(); setToast('Выделите область не меньше 5% изображения.'); return;
          }
          remember(item);
          item.options.crop = item.cropDraft;
          item.cropDraft = null;
          item.cropMode = false;
          markDirty(item);
          renderAll();
          return;
        }
        var drawing = item.drawingDraft;
        item.drawingDraft = null;
        if (!drawing) return;
        if (drawing.type !== 'stroke' && drawing.type !== 'retouch' && drawing.type !== 'clone' && Math.hypot(drawing.points[1].x - drawing.points[0].x, drawing.points[1].y - drawing.points[0].y) < 0.008) {
          drawAnnotationPreview(art, item); return;
        }
        remember(item);
        item.options.annotations.push(drawing);
        selectedLayerIndex = item.options.annotations.length - 1;
        selectedRasterId = null;
        markDirty(item);
        renderAll();
      }
      activePointerId = event.pointerId;
      cancelActivePointer = cancelDrag;
      art.setPointerCapture(event.pointerId);
      art.addEventListener('pointermove', move);
      art.addEventListener('pointerup', finish);
      art.addEventListener('pointercancel', finish);
      event.preventDefault();
    });
    root.addEventListener('pointermove', function (event) {
      if (event.pointerType !== 'touch' || !touchPoints.has(event.pointerId)) return;
      touchPoints.set(event.pointerId, { x: event.clientX, y: event.clientY });
      if (!pinchGesture || !pinchGesture.ids.every(function (id) { return touchPoints.has(id); })) return;
      var first = touchPoints.get(pinchGesture.ids[0]);
      var second = touchPoints.get(pinchGesture.ids[1]);
      var art = pinchGesture.art;
      var center = art.getBoundingClientRect();
      var x = (first.x + second.x) / 2 - center.left - art.clientWidth / 2;
      var y = (first.y + second.y) / 2 - center.top - art.clientHeight / 2;
      var distance = Math.max(24, Math.hypot(first.x - second.x, first.y - second.y));
      zoomPercent = Math.max(100, Math.min(500, Math.round(pinchGesture.zoom * distance / pinchGesture.distance)));
      var ratio = zoomPercent / pinchGesture.zoom;
      panX = x - (pinchGesture.x - pinchGesture.panX) * ratio;
      panY = y - (pinchGesture.y - pinchGesture.panY) * ratio;
      applyView();
      renderActions();
      event.preventDefault();
    });
    function endTouch(event) {
      if (event.pointerType !== 'touch' || !touchPoints.has(event.pointerId)) return;
      touchPoints.delete(event.pointerId);
      if (pinchGesture && !pinchGesture.ids.every(function (id) { return touchPoints.has(id); })) pinchGesture = null;
    }
    root.addEventListener('pointerup', endTouch);
    root.addEventListener('pointercancel', endTouch);
    root.addEventListener('input', function (event) {
      var item = selected();
      if (event.target.matches('[data-mss-compare-range]')) {
        splitPercent = Number(event.target.value);
        var frame = root.querySelector('[data-mss-compare]');
        if (frame) { frame.style.setProperty('--mss-split', event.target.value + '%'); frame.classList.toggle('is-comparing', splitPercent > 0); }
        var output = root.querySelector('[data-mss-compare-value]');
        if (output) output.textContent = event.target.value + '%';
        return;
      }
      if (event.target.matches('[data-mss-draw-size]')) {
        if (activeTool === 'retouch') retouchSize = Number(event.target.value);
        else if (activeTool === 'clone') cloneSize = Number(event.target.value);
        else drawSize = Number(event.target.value);
        root.querySelector('[data-mss-draw-size-value]').textContent = String(activeTool === 'retouch' ? retouchSize : activeTool === 'clone' ? cloneSize : drawSize);
        return;
      }
      if (event.target.matches('[data-mss-draw-opacity]')) {
        drawOpacity = Number(event.target.value);
        root.querySelector('[data-mss-draw-opacity-value]').textContent = drawOpacity + '%';
        return;
      }
      if (event.target.matches('[data-mss-retouch-strength]')) {
        retouchStrength = Number(event.target.value);
        root.querySelector('[data-mss-retouch-strength-value]').textContent = String(retouchStrength);
        return;
      }
      if (event.target.matches('[data-mss-draw-color]')) { drawColor = event.target.value; return; }
      if (event.target.matches('[data-mss-draw-text]')) { drawText = event.target.value; return; }
      if (event.target.matches('[data-mss-raster-opacity],[data-mss-raster-scale]')) {
        var shown = event.target.parentNode.querySelector('output');
        if (shown) shown.textContent = event.target.value + '%';
        return;
      }
      if (!item || running || !event.target.matches('[data-mss-slider]')) return;
      var key = event.target.dataset.mssSlider;
      if (item.editingSlider !== key) { remember(item); item.editingSlider = key; }
      item.options[key] = Number(event.target.value);
      markDirty(item);
      var value = root.querySelector('[data-mss-value="' + key + '"]');
      if (value) value.textContent = String(item.options[key]);
      renderList();
      renderPreview();
      renderActions();
    });
    root.addEventListener('change', function (event) {
      if (!event.target.matches('[data-mss-raster-opacity],[data-mss-raster-scale]')) return;
      var rasterItem = selected();
      var raster = selectedRaster(rasterItem);
      if (!raster || running) return;
      if (event.target.matches('[data-mss-raster-opacity]')) {
        var nextOpacity = Number(event.target.value) / 100;
        if (nextOpacity === raster.opacity) return;
        remember(rasterItem);
        raster.opacity = nextOpacity;
      } else {
        var nextWidth = Number(event.target.value) / 100;
        var ratio = raster.height / raster.width;
        var nextHeight = nextWidth * ratio;
        if (nextWidth === raster.width) return;
        remember(rasterItem);
        var centerX = raster.x + raster.width / 2;
        var centerY = raster.y + raster.height / 2;
        raster.width = nextWidth;
        raster.height = nextHeight;
        raster.x = Math.max(0, Math.min(1 - nextWidth, centerX - nextWidth / 2));
        raster.y = Math.max(0, Math.min(1 - nextHeight, centerY - nextHeight / 2));
      }
      markDirty(rasterItem); renderAll();
    });
    root.addEventListener('change', function (event) {
      if (!event.target.matches('[data-mss-layer-opacity]')) return;
      var item = selected();
      var entry = item && item.options.annotations[selectedLayerIndex];
      if (!entry || entry.type === 'redact' || entry.type === 'retouch' || entry.type === 'clone' || running) return;
      var opacity = Number(event.target.value) / 100;
      if (opacity === (entry.opacity == null ? 1 : entry.opacity)) return;
      remember(item);
      entry.opacity = opacity;
      markDirty(item); renderAll();
    });
    root.addEventListener('change', function (event) {
      if (event.target === el.file) { addFiles(el.file.files); el.file.value = ''; return; }
      if (event.target.matches('[data-mss-raster-input]')) { var rasterFile = event.target.files && event.target.files[0]; event.target.value = ''; if (rasterFile) addRasterFile(rasterFile); return; }
      if (event.target.matches('[data-mss-slider]')) { var sliderItem = selected(); if (sliderItem) { sliderItem.editingSlider = null; renderControls(); } return; }
      if (event.target.matches('[data-mss-format]')) { var item = selected(); if (item && !running && item.options.outputFormat !== event.target.value) { remember(item); item.options.outputFormat = event.target.value; markDirty(item); renderList(); renderPreview(); renderControls(); renderActions(); } }
    });
    root.addEventListener('wheel', function (event) {
      if (!event.target.closest('[data-mss-compare-art]') || !selected()) return;
      event.preventDefault();
      zoomTo(zoomPercent + (event.deltaY < 0 ? 25 : -25), event.clientX, event.clientY);
    }, { passive: false });
    function onShortcut(event) {
      if (event.key === 'Escape' && workspaceOpen && !event.defaultPrevented) {
        event.preventDefault();
        if (settingsOpen) { settingsOpen = false; renderActions(); settingsToggle.focus(); }
        else { workspaceOpen = false; renderActions(); root.querySelector('[data-mss-expand]').focus(); }
        return;
      }
      if (!workspaceOpen || !selected() || (event.target && event.target.closest && event.target.closest('input,textarea,select,[contenteditable="true"]'))) return;
      if (event.code === 'Space' && !event.repeat) { spaceHeld = true; event.preventDefault(); }
      if (!event.altKey && !event.ctrlKey && !event.metaKey && ['ArrowUp', 'ArrowDown', 'ArrowLeft', 'ArrowRight'].indexOf(event.key) >= 0 && activeTool === 'hand') {
        event.preventDefault();
        var step = event.shiftKey ? 80 : 32;
        if (event.key === 'ArrowUp') panY += step;
        if (event.key === 'ArrowDown') panY -= step;
        if (event.key === 'ArrowLeft') panX += step;
        if (event.key === 'ArrowRight') panX -= step;
        applyView();
      }
      if (!event.altKey && !event.ctrlKey && !event.metaKey && ['+', '=', '-'].indexOf(event.key) >= 0) {
        event.preventDefault();
        zoomTo(zoomPercent + (event.key === '-' ? -25 : 25));
      }
      if (!event.altKey && !event.ctrlKey && !event.metaKey && event.key === '0') {
        event.preventDefault();
        panX = 0; panY = 0; zoomTo(100); applyView();
      }
      if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'z') {
        event.preventDefault();
        if (event.shiftKey) redo(selected()); else undo(selected());
      }
    }
    function onShortcutRelease(event) { if (event.code === 'Space') spaceHeld = false; }
    root.addEventListener('keydown', onShortcut);
    root.addEventListener('keyup', onShortcutRelease);
    ['dragenter', 'dragover'].forEach(function (name) { el.drop.addEventListener(name, function (event) { event.preventDefault(); el.drop.classList.add('is-dragover'); }); });
    ['dragleave', 'drop'].forEach(function (name) { el.drop.addEventListener(name, function (event) { event.preventDefault(); el.drop.classList.remove('is-dragover'); }); });
    el.drop.addEventListener('drop', function (event) { if (event.dataTransfer) addFiles(event.dataTransfer.files); });
    function onPaste(event) {
      if (!root.isConnected || !event.clipboardData) return;
      if (event.target && event.target.closest && event.target.closest('input,textarea,[contenteditable="true"]')) return;
      var images = Array.from(event.clipboardData.items || []).filter(function (entry) { return entry.kind === 'file' && ALLOWED_TYPES.has(entry.type); }).map(function (entry) { return entry.getAsFile(); }).filter(Boolean);
      if (!images.length) return;
      event.preventDefault();
      var time = new Date();
      var stamp = [time.getFullYear(), String(time.getMonth() + 1).padStart(2, '0'), String(time.getDate()).padStart(2, '0'), String(time.getHours()).padStart(2, '0'), String(time.getMinutes()).padStart(2, '0')].join('-');
      addFiles(images.map(function (blob, index) { var ext = blob.type === 'image/jpeg' ? '.jpg' : blob.type === 'image/webp' ? '.webp' : '.png'; return new File([blob], 'screenshot-' + stamp + (images.length > 1 ? '-' + (index + 1) : '') + ext, { type: blob.type, lastModified: Date.now() }); }));
    }
    root.addEventListener('paste', onPaste);
    window.addEventListener('resize', syncPreviewGeometry);
    var disposed = false;
    function destroy() {
      if (disposed) return;
      disposed = true;
      if (toastTimer) window.clearTimeout(toastTimer);
      if (retouchPreviewFrame) window.cancelAnimationFrame(retouchPreviewFrame);
      core.disposePreviewCloneCache(clonePreviewCache);
      core.disposePreviewRetouchCache(retouchPreviewCache);
      core.disposePreviewCloneRetouchCache(cloneRetouchPreviewCache);
      items.forEach(function (item) {
        if (item.controller) item.controller.abort();
        if (item.originalUrl) URL.revokeObjectURL(item.originalUrl);
        if (item.thumbUrl) URL.revokeObjectURL(item.thumbUrl);
        if (item.resultUrl) URL.revokeObjectURL(item.resultUrl);
        item.rasterSources.forEach(function (source) { URL.revokeObjectURL(source.url); });
      });
      root.removeEventListener('paste', onPaste);
      root.removeEventListener('keydown', onShortcut);
      root.removeEventListener('keyup', onShortcutRelease);
      window.removeEventListener('resize', scheduleToolScroll);
      if (toolResizeObserver) toolResizeObserver.disconnect();
      window.removeEventListener('resize', syncPreviewGeometry);
      window.removeEventListener('pagehide', onPageHide);
      items.length = 0;
    }
    function onPageHide(event) { if (!event.persisted) destroy(); }
    window.addEventListener('pagehide', onPageHide);
    renderAll();
    return { destroy: destroy };
  }
