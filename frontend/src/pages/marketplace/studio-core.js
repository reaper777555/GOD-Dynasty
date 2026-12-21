/* GOD Screenshot Studio — browser-only image processing (no network I/O). */
const marketStudioCore = (function () {
  'use strict';

  var HARD_MAX_BYTES = 1500000;
  var DEFAULT_TARGET_BYTES = 1400000;
  var MAX_INPUT_BYTES = 100000000;
  var MAX_INPUT_PIXELS = 48000000;
  var MAX_SMOOTHING_PIXELS = 12000000;
  var MAX_CLONE_PIXELS = 4000000;
  var MAX_CLONE_STROKES = 24;
  var MAX_INPUT_SIDE = 16384;
  var MIN_OUTPUT_SIDE = 160;
  var MAX_ANNOTATIONS = 160;
  var MAX_STROKE_POINTS = 768;
  var MAX_RASTER_LAYERS = 6;
  var MAX_RASTER_FILE_BYTES = 12000000;
  var MAX_RASTER_TOTAL_BYTES = 24000000;
  var MAX_RASTER_PIXELS = 8000000;
  var MAX_RASTER_TOTAL_PIXELS = 24000000;
  var PRESETS = Object.freeze({
    original: { brightness: 0, contrast: 0, saturation: 0, extra: '' },
    none: { brightness: 0, contrast: 0, saturation: 0, extra: '' },
    enhance: { brightness: 2, contrast: 7, saturation: 8, extra: '' },
    vivid: { brightness: 2, contrast: 9, saturation: 24, extra: '' },
    warm: { brightness: 2, contrast: 4, saturation: 8, extra: 'sepia(12%) hue-rotate(-8deg)' },
    cool: { brightness: 1, contrast: 5, saturation: 5, extra: 'hue-rotate(8deg)' },
    monochrome: { brightness: 0, contrast: 5, saturation: -100, extra: '' },
    grayscale: { brightness: 0, contrast: 5, saturation: -100, extra: '' },
    soft: { brightness: 4, contrast: -7, saturation: -5, extra: '' }
  });

  function studioError(code, message) {
    var error = new Error(message);
    error.code = code;
    return error;
  }

  function abortError() {
    var error = studioError('ABORTED', 'Обработка изображения отменена.');
    error.name = 'AbortError';
    return error;
  }

  function checkAbort(signal) {
    if (signal && signal.aborted) throw abortError();
  }

  function emit(callback, payload) {
    if (typeof callback === 'function') {
      try { callback(payload); } catch (_) { /* Progress listeners cannot corrupt export. */ }
    }
  }

  function boundedNumber(value, name, fallback, min, max) {
    if (value === undefined || value === null || value === '') return fallback;
    var number = Number(value);
    if (!Number.isFinite(number) || number < min || number > max) {
      throw studioError('INVALID_OPTIONS', name + ' должен быть от ' + min + ' до ' + max + '.');
    }
    return number;
  }

  function normalizeAnnotations(value) {
    if (value == null) return [];
    if (!Array.isArray(value) || value.length > MAX_ANNOTATIONS) {
      throw studioError('INVALID_OPTIONS', 'Слишком много пометок на изображении.');
    }
    if (value.filter(function (entry) { return entry && entry.type === 'clone'; }).length > MAX_CLONE_STROKES) {
      throw studioError('CLONE_LIMIT', 'Допускается не больше 24 мазков штампа на фото.');
    }
    return value.map(function (entry) {
      if (!entry || ['stroke', 'arrow', 'rect', 'redact', 'text', 'retouch', 'clone'].indexOf(entry.type) < 0 ||
          !Array.isArray(entry.points) || !entry.points.length || entry.points.length > MAX_STROKE_POINTS ||
          (['arrow', 'rect', 'redact'].indexOf(entry.type) >= 0 && entry.points.length !== 2) ||
          (entry.type === 'text' && entry.points.length !== 1)) {
        throw studioError('INVALID_OPTIONS', 'Неверная пометка на изображении.');
      }
      var color = String(entry.color || '#a78bfa');
      if (!/^#[0-9a-f]{6}$/i.test(color)) throw studioError('INVALID_OPTIONS', 'Неверный цвет пометки.');
      if (entry.type === 'text' && (!String(entry.text || '').trim() || String(entry.text).length > 80 || /[\u0000-\u001f]/.test(String(entry.text)))) {
        throw studioError('INVALID_OPTIONS', 'Текст пометки должен быть от 1 до 80 символов без переносов.');
      }
      var strength = entry.type === 'retouch' ? boundedNumber(entry.strength, 'Сила сглаживания', 2, 1, 3) : 0;
      if (entry.type === 'retouch' && !Number.isInteger(strength)) throw studioError('INVALID_OPTIONS', 'Сила сглаживания должна быть целым числом от 1 до 3.');
      var sample = null;
      if (entry.type === 'clone') {
        if (!entry.source || typeof entry.source !== 'object' || entry.source.x == null || entry.source.y == null) {
          throw studioError('INVALID_OPTIONS', 'Для штампа выберите точку-источник на фото.');
        }
        sample = {
          x: boundedNumber(entry.source.x, 'Источник штампа X', null, 0, 1),
          y: boundedNumber(entry.source.y, 'Источник штампа Y', null, 0, 1)
        };
      }
      return {
        type: entry.type,
        color: color,
        opacity: entry.type === 'redact' || entry.type === 'clone' ? 1 : boundedNumber(entry.opacity, 'Непрозрачность пометки', 1, 0.1, 1),
        width: boundedNumber(entry.width, 'Толщина линии', 0.004, 0.0002, entry.type === 'retouch' || entry.type === 'clone' ? 0.5 : 0.08),
        strength: strength,
        source: sample,
        text: entry.type === 'text' ? String(entry.text).trim() : '',
        points: entry.points.map(function (point) {
          if (!point || typeof point !== 'object' || point.x == null || point.y == null) {
            throw studioError('INVALID_OPTIONS', 'Неверные координаты пометки.');
          }
          return {
            x: boundedNumber(point.x, 'Координата X', null, 0, 1),
            y: boundedNumber(point.y, 'Координата Y', null, 0, 1)
          };
        })
      };
    });
  }

  function normalizeRasterLayers(value) {
    if (value == null) return [];
    if (!Array.isArray(value) || value.length > MAX_RASTER_LAYERS) {
      throw studioError('RASTER_LIMIT', 'Допускается не более шести дополнительных изображений.');
    }
    var totalBytes = 0;
    return value.map(function (entry) {
      if (!entry || !(entry.blob instanceof Blob) || !entry.blob.size || entry.blob.size > MAX_RASTER_FILE_BYTES) {
        throw studioError('RASTER_LIMIT', 'Дополнительное изображение должно быть не больше 12 МБ.');
      }
      totalBytes += entry.blob.size;
      if (totalBytes > MAX_RASTER_TOTAL_BYTES) throw studioError('RASTER_LIMIT', 'Дополнительные изображения вместе должны быть не больше 24 МБ.');
      var x = boundedNumber(entry.x, 'Положение слоя X', null, 0, 1);
      var y = boundedNumber(entry.y, 'Положение слоя Y', null, 0, 1);
      var width = boundedNumber(entry.width, 'Ширина слоя', null, 0.01, 1);
      var height = boundedNumber(entry.height, 'Высота слоя', null, 0.01, 1);
      if (x + width > 1.000001 || y + height > 1.000001) throw studioError('INVALID_OPTIONS', 'Слой выходит за границы изображения.');
      return { blob: entry.blob, x: x, y: y, width: width, height: height,
        opacity: boundedNumber(entry.opacity, 'Непрозрачность слоя', 1, 0.1, 1) };
    });
  }

  function normalizeOptions(raw) {
    var options = raw || {};
    var preset = String(options.preset || 'original');
    if (!Object.prototype.hasOwnProperty.call(PRESETS, preset)) {
      throw studioError('INVALID_OPTIONS', 'Неизвестный фильтр: ' + preset + '.');
    }
    var outputFormat = String(options.outputFormat || 'auto').toLowerCase();
    if (['auto', 'webp', 'jpeg', 'png'].indexOf(outputFormat) < 0) {
      throw studioError('INVALID_OPTIONS', 'Недопустимый формат результата.');
    }
    var maxBytes = Math.floor(boundedNumber(options.maxBytes, 'Максимальный размер', HARD_MAX_BYTES, 16000, HARD_MAX_BYTES));
    var targetBytes = Math.min(maxBytes, Math.floor(boundedNumber(options.targetBytes, 'Целевой размер', DEFAULT_TARGET_BYTES, 16000, HARD_MAX_BYTES)));
    var rotation = boundedNumber(options.rotation, 'Поворот', 0, 0, 270);
    if ([0, 90, 180, 270].indexOf(rotation) < 0) throw studioError('INVALID_OPTIONS', 'Поворот должен быть кратен 90°');
    var smoothing = boundedNumber(options.smoothing, 'Сглаживание', 0, 0, 3);
    if (!Number.isInteger(smoothing)) throw studioError('INVALID_OPTIONS', 'Сглаживание должно быть целым числом от 0 до 3.');
    var crop = null;
    if (options.crop != null) {
      if (!options.crop || typeof options.crop !== 'object') throw studioError('INVALID_OPTIONS', 'Неверная область кадрирования.');
      var x = boundedNumber(options.crop.x, 'Кадрирование X', 0, 0, 1);
      var y = boundedNumber(options.crop.y, 'Кадрирование Y', 0, 0, 1);
      var width = boundedNumber(options.crop.width, 'Ширина кадрирования', 1, 0.05, 1);
      var height = boundedNumber(options.crop.height, 'Высота кадрирования', 1, 0.05, 1);
      if (x + width > 1.000001 || y + height > 1.000001) throw studioError('INVALID_OPTIONS', 'Кадрирование выходит за границу изображения.');
      crop = { x: x, y: y, width: width, height: height };
    }
    return {
      preset: preset,
      outputFormat: outputFormat,
      brightness: boundedNumber(options.brightness, 'Яркость', 0, -100, 100),
      contrast: boundedNumber(options.contrast, 'Контраст', 0, -100, 100),
      saturation: boundedNumber(options.saturation, 'Насыщенность', 0, -100, 100),
      rotation: rotation,
      smoothing: smoothing,
      crop: crop,
      annotations: normalizeAnnotations(options.annotations),
      rasterLayers: normalizeRasterLayers(options.rasterLayers),
      maxBytes: maxBytes,
      targetBytes: targetBytes,
      signal: options.signal || null,
      onProgress: options.onProgress
    };
  }

  // Draw vector marks in original-image coordinates. The caller supplies a
  // mapper so preview and final export use exactly the same stroke geometry.
  function paintAnnotations(context, annotations, mapPoint, lineScale) {
    annotations.forEach(function (entry) {
      if (entry.type === 'retouch' || entry.type === 'clone') return;
      var points = entry.points.map(mapPoint);
      var lineWidth = Math.max(1, entry.width * lineScale);
      context.save();
      context.filter = 'none';
      context.globalCompositeOperation = 'source-over';
      context.globalAlpha = entry.type === 'redact' ? 1 : entry.opacity;
      context.strokeStyle = entry.color;
      context.fillStyle = entry.type === 'redact' ? '#080a11' : entry.color;
      context.lineWidth = lineWidth;
      context.lineCap = 'round';
      context.lineJoin = 'round';
      if (entry.type === 'text') {
        if (entry.text) {
          context.font = '700 ' + Math.max(9, lineWidth * 3) + 'px system-ui, sans-serif';
          context.textBaseline = 'alphabetic';
          context.fillText(entry.text, points[0].x, points[0].y);
        }
      } else if (entry.type === 'stroke') {
        context.beginPath();
        context.moveTo(points[0].x, points[0].y);
        if (points.length === 1) context.lineTo(points[0].x + 0.01, points[0].y + 0.01);
        else for (var i = 1; i < points.length; i++) context.lineTo(points[i].x, points[i].y);
        context.stroke();
      } else if (entry.type === 'rect' || entry.type === 'redact') {
        var left = Math.min(points[0].x, points[1].x);
        var top = Math.min(points[0].y, points[1].y);
        var width = Math.abs(points[1].x - points[0].x);
        var height = Math.abs(points[1].y - points[0].y);
        if (entry.type === 'redact') context.fillRect(left, top, width, height);
        else context.strokeRect(left, top, width, height);
      } else if (entry.type === 'arrow') {
        var a = points[0];
        var b = points[1];
        var angle = Math.atan2(b.y - a.y, b.x - a.x);
        var head = Math.min(40, Math.max(10, lineWidth * 5));
        context.beginPath();
        context.moveTo(a.x, a.y);
        context.lineTo(b.x, b.y);
        context.moveTo(b.x - head * Math.cos(angle - Math.PI / 6), b.y - head * Math.sin(angle - Math.PI / 6));
        context.lineTo(b.x, b.y);
        context.lineTo(b.x - head * Math.cos(angle + Math.PI / 6), b.y - head * Math.sin(angle + Math.PI / 6));
        context.stroke();
      }
      context.restore();
    });
  }

  function requireBlurFilter(context, radius) {
    if (!('filter' in context)) throw studioError('RETOUCH_UNSUPPORTED', 'Этот браузер не поддерживает локальное сглаживание Canvas. Другие инструменты остаются доступны.');
    context.filter = 'blur(' + radius + 'px)';
    if (!/blur\(/.test(String(context.filter))) {
      throw studioError('RETOUCH_UNSUPPORTED', 'Этот браузер не поддерживает локальное сглаживание Canvas. Другие инструменты остаются доступны.');
    }
  }

  function supportsSelectiveSmoothing() {
    if (typeof document === 'undefined') return false;
    try {
      var probe = makeCanvas(1, 1);
      requireBlurFilter(probe.context, 2);
      probe.canvas.width = 0; probe.canvas.height = 0;
      return true;
    } catch (_) { return false; }
  }

  // Local smoothing is a soft-edged mask over a blurred copy of the current
  // raster. Unpainted pixels and later vector annotations remain untouched.
  // Preview passes reusable surfaces so a pointer move never re-blurs pixels.
  // Clone stamp copies donor pixels through a brush mask. The donor is the
  // untouched source, not the destination being changed by earlier strokes.
  // This preserves texture inside the stroke instead of synthesizing detail.
  function paintCloneStrokes(context, donor, clones, mapPoint, lineScale) {
    if (!clones.length) return;
    if (donor.width * donor.height > MAX_CLONE_PIXELS) {
      throw studioError('CLONE_TOO_LARGE', 'Штамп доступен для исходника до 4 Мп. Выберите изображение меньшего размера.');
    }
    clones.forEach(function (entry) {
      var points = entry.points.map(mapPoint);
      var first = points[0];
      var sample = mapPoint(entry.source);
      var offsetX = Math.round(sample.x - first.x);
      var offsetY = Math.round(sample.y - first.y);
      var width = Math.max(2, entry.width * lineScale);
      var radius = width / 2 + 2;
      var left = Math.max(0, Math.floor(Math.min.apply(null, points.map(function (point) { return point.x; })) - radius));
      var top = Math.max(0, Math.floor(Math.min.apply(null, points.map(function (point) { return point.y; })) - radius));
      var right = Math.min(context.canvas.width, Math.ceil(Math.max.apply(null, points.map(function (point) { return point.x; })) + radius));
      var bottom = Math.min(context.canvas.height, Math.ceil(Math.max.apply(null, points.map(function (point) { return point.y; })) + radius));
      if (right <= left || bottom <= top) return;
      var patch = makeCanvas(right - left, bottom - top);
      var mask = makeCanvas(right - left, bottom - top);
      try {
        patch.context.imageSmoothingEnabled = false;
        patch.context.drawImage(donor, -offsetX - left, -offsetY - top);
        mask.context.fillStyle = '#fff';
        mask.context.strokeStyle = '#fff';
        mask.context.lineWidth = width;
        mask.context.lineCap = 'round';
        mask.context.lineJoin = 'round';
        mask.context.beginPath();
        if (points.length === 1) {
          mask.context.arc(first.x - left, first.y - top, width / 2, 0, Math.PI * 2);
          mask.context.fill();
        } else {
          mask.context.moveTo(first.x - left, first.y - top);
          for (var i = 1; i < points.length; i++) mask.context.lineTo(points[i].x - left, points[i].y - top);
          mask.context.stroke();
        }
        patch.context.globalCompositeOperation = 'destination-in';
        patch.context.drawImage(mask.canvas, 0, 0);
        patch.context.globalCompositeOperation = 'source-over';
        context.save();
        context.setTransform(1, 0, 0, 1, 0, 0);
        context.drawImage(patch.canvas, left, top);
        context.restore();
      } finally {
        patch.canvas.width = 0; patch.canvas.height = 0;
        mask.canvas.width = 0; mask.canvas.height = 0;
      }
    });
  }

  function disposePreviewCloneCache(cache) {
    if (!cache) return;
    if (cache.source && cache.source.canvas) {
      cache.source.canvas.width = 0;
      cache.source.canvas.height = 0;
    }
    delete cache.source;
    cache.key = '';
  }

  function paintPreviewClones(context, image, annotations, bounds, cssFilter, dpr, cache) {
    var clones = normalizeAnnotations(annotations).filter(function (entry) { return entry.type === 'clone'; });
    if (!clones.length || !image || !image.naturalWidth || !bounds) return;
    if (image.naturalWidth * image.naturalHeight > MAX_CLONE_PIXELS) {
      throw studioError('CLONE_TOO_LARGE', 'Штамп доступен для исходника до 4 Мп. Выберите изображение меньшего размера.');
    }
    if (!cache) throw studioError('INVALID_OPTIONS', 'Нет кэша предпросмотра штампа.');
    var key = [image.currentSrc || image.src, cssFilter, context.canvas.width, context.canvas.height,
      bounds.x, bounds.y, bounds.width, bounds.height, dpr].join('|');
    if (cache.key !== key) {
      disposePreviewCloneCache(cache);
      cache.source = makeCanvas(context.canvas.width, context.canvas.height);
      try {
        if (!('filter' in cache.source.context)) throw studioError('CLONE_UNSUPPORTED', 'Штамп требует поддержки Canvas-фильтров.');
        cache.source.context.filter = cssFilter || 'none';
        cache.source.context.drawImage(image, bounds.x * dpr, bounds.y * dpr, bounds.width * dpr, bounds.height * dpr);
        cache.source.context.filter = 'none';
        cache.key = key;
      } catch (error) { disposePreviewCloneCache(cache); throw error; }
    }
    paintCloneStrokes(context, cache.source.canvas, clones, function (point) {
      return { x: (bounds.x + point.x * bounds.width) * dpr, y: (bounds.y + point.y * bounds.height) * dpr };
    }, Math.min(bounds.width, bounds.height) * dpr);
  }

  function paintSelectiveSmoothing(context, sourceCanvas, retouches, mapPoint, lineScale, blurRadius, cache) {
    if (!retouches.length) return;
    if (sourceCanvas.width * sourceCanvas.height > MAX_SMOOTHING_PIXELS) {
      throw studioError('RETOUCH_TOO_LARGE', 'Локальное сглаживание доступно до 12 Мп. Уменьшите исходное изображение.');
    }
    var soft = cache ? cache.soft : makeCanvas(sourceCanvas.width, sourceCanvas.height);
    var mask = cache ? cache.mask : makeCanvas(sourceCanvas.width, sourceCanvas.height);
    try {
      soft.context.globalCompositeOperation = 'source-over';
      soft.context.filter = 'none';
      soft.context.clearRect(0, 0, soft.canvas.width, soft.canvas.height);
      mask.context.clearRect(0, 0, mask.canvas.width, mask.canvas.height);
      if (!cache) requireBlurFilter(soft.context, blurRadius);
      soft.context.drawImage(cache ? cache.blurred.canvas : sourceCanvas, 0, 0);
      if (!cache) soft.context.filter = 'none';
      retouches.forEach(function (entry) {
        var points = entry.points.map(mapPoint);
        var width = Math.max(2, entry.width * lineScale);
        var alpha = Math.min(0.82, 0.2 + entry.strength * 0.19);
        mask.context.save();
        mask.context.strokeStyle = 'rgba(255,255,255,' + alpha + ')';
        mask.context.fillStyle = 'rgba(255,255,255,' + alpha + ')';
        mask.context.lineWidth = width;
        mask.context.lineCap = 'round';
        mask.context.lineJoin = 'round';
        mask.context.shadowColor = 'rgba(255,255,255,' + alpha * 0.45 + ')';
        mask.context.shadowBlur = Math.min(12, Math.max(1, width * 0.16));
        if (points.length === 1) {
          mask.context.beginPath();
          mask.context.arc(points[0].x, points[0].y, width / 2, 0, Math.PI * 2);
          mask.context.fill();
        } else {
          mask.context.beginPath();
          mask.context.moveTo(points[0].x, points[0].y);
          for (var i = 1; i < points.length; i++) mask.context.lineTo(points[i].x, points[i].y);
          mask.context.stroke();
        }
        mask.context.restore();
      });
      soft.context.globalCompositeOperation = 'destination-in';
      soft.context.drawImage(mask.canvas, 0, 0);
      context.save();
      context.setTransform(1, 0, 0, 1, 0, 0);
      context.drawImage(soft.canvas, 0, 0);
      context.restore();
    } finally {
      if (!cache) {
        soft.canvas.width = 0; soft.canvas.height = 0;
        mask.canvas.width = 0; mask.canvas.height = 0;
      }
    }
  }

  function disposePreviewRetouchCache(cache) {
    if (!cache) return;
    ['blurred', 'soft', 'mask'].forEach(function (name) {
      if (cache[name] && cache[name].canvas) { cache[name].canvas.width = 0; cache[name].canvas.height = 0; }
      delete cache[name];
    });
    cache.key = '';
  }

  function paintPreviewRetouches(context, image, annotations, bounds, cssFilter, dpr, cache) {
    var retouches = normalizeAnnotations(annotations).filter(function (entry) { return entry.type === 'retouch'; });
    if (!retouches.length || !image || !image.naturalWidth || !bounds) return;
    if (!cache) throw studioError('INVALID_OPTIONS', 'Нет кэша предпросмотра сглаживания.');
    var key = [image.currentSrc || image.src, cssFilter, context.canvas.width, context.canvas.height,
      bounds.x, bounds.y, bounds.width, bounds.height, dpr].join('|');
    if (cache.key !== key) {
      disposePreviewRetouchCache(cache);
      var source = makeCanvas(context.canvas.width, context.canvas.height);
      try {
        if (!('filter' in source.context)) throw studioError('RETOUCH_UNSUPPORTED', 'Этот браузер не поддерживает локальное сглаживание Canvas.');
        source.context.filter = cssFilter || 'none';
        if (cssFilter && cssFilter !== 'none' && source.context.filter === 'none') {
          throw studioError('RETOUCH_UNSUPPORTED', 'Этот браузер не поддерживает фильтр предпросмотра Canvas.');
        }
        source.context.drawImage(image, bounds.x * dpr, bounds.y * dpr, bounds.width * dpr, bounds.height * dpr);
        cache.blurred = makeCanvas(context.canvas.width, context.canvas.height);
        requireBlurFilter(cache.blurred.context, 2.2 * dpr);
        cache.blurred.context.drawImage(source.canvas, 0, 0);
        cache.blurred.context.filter = 'none';
        cache.soft = makeCanvas(context.canvas.width, context.canvas.height);
        cache.mask = makeCanvas(context.canvas.width, context.canvas.height);
        cache.key = key;
      } catch (error) { disposePreviewRetouchCache(cache); throw error; }
      finally { source.canvas.width = 0; source.canvas.height = 0; }
    }
    paintSelectiveSmoothing(context, cache.blurred.canvas, retouches, function (point) {
      return { x: (bounds.x + point.x * bounds.width) * dpr, y: (bounds.y + point.y * bounds.height) * dpr };
    }, Math.min(bounds.width, bounds.height) * dpr, 2.2 * dpr, cache);
  }

  function disposePreviewCloneRetouchCache(cache) {
    if (!cache) return;
    ['base', 'blurred', 'soft', 'mask'].forEach(function (name) {
      if (cache[name] && cache[name].canvas) cache[name].canvas.width = cache[name].canvas.height = 0;
      delete cache[name];
    });
    cache.key = '';
  }

  // In the export, clone is applied before filters and selective smoothing.
  // Keep that order when both brushes overlap instead of blurring the original
  // image over a clone-only preview layer.
  function paintPreviewCloneRetouches(context, image, annotations, bounds, cssFilter, smoothing, dpr, cache) {
    var validated = normalizeAnnotations(annotations);
    var clones = validated.filter(function (entry) { return entry.type === 'clone'; });
    var retouches = validated.filter(function (entry) { return entry.type === 'retouch'; });
    if (!clones.length || !retouches.length || !image || !image.naturalWidth || !bounds) return;
    if (image.naturalWidth * image.naturalHeight > MAX_CLONE_PIXELS) {
      throw studioError('CLONE_TOO_LARGE', 'Штамп доступен для исходника до 4 Мп. Выберите изображение меньшего размера.');
    }
    if (!cache) throw studioError('INVALID_OPTIONS', 'Нет кэша предпросмотра штампа и сглаживания.');
    var key = [image.currentSrc || image.src, cssFilter, smoothing, context.canvas.width, context.canvas.height,
      bounds.x, bounds.y, bounds.width, bounds.height, dpr, JSON.stringify(clones)].join('|');
    if (cache.key !== key) {
      disposePreviewCloneRetouchCache(cache);
      var donor = makeCanvas(context.canvas.width, context.canvas.height);
      var working = makeCanvas(context.canvas.width, context.canvas.height);
      try {
        donor.context.drawImage(image, bounds.x * dpr, bounds.y * dpr, bounds.width * dpr, bounds.height * dpr);
        working.context.drawImage(donor.canvas, 0, 0);
        paintCloneStrokes(working.context, donor.canvas, clones, function (point) {
          return { x: (bounds.x + point.x * bounds.width) * dpr, y: (bounds.y + point.y * bounds.height) * dpr };
        }, Math.min(bounds.width, bounds.height) * dpr);
        cache.base = makeCanvas(context.canvas.width, context.canvas.height);
        if (!('filter' in cache.base.context)) throw studioError('RETOUCH_UNSUPPORTED', 'Этот браузер не поддерживает фильтр предпросмотра Canvas.');
        cache.base.context.filter = cssFilter || 'none';
        if (cssFilter && cssFilter !== 'none' && cache.base.context.filter === 'none') {
          throw studioError('RETOUCH_UNSUPPORTED', 'Этот браузер не поддерживает фильтр предпросмотра Canvas.');
        }
        cache.base.context.drawImage(working.canvas, 0, 0);
        cache.base.context.filter = 'none';
        var displayScale = Math.min(bounds.width * dpr / image.naturalWidth, bounds.height * dpr / image.naturalHeight);
        if (smoothing > 0) {
          working.context.clearRect(0, 0, working.canvas.width, working.canvas.height);
          working.context.drawImage(cache.base.canvas, 0, 0);
          cache.base.context.save();
          cache.base.context.globalAlpha = smoothing * 0.13;
          requireBlurFilter(cache.base.context, Math.max(0.01, smoothing * 0.35 * displayScale));
          cache.base.context.drawImage(working.canvas, 0, 0);
          cache.base.context.restore();
        }
        cache.blurred = makeCanvas(context.canvas.width, context.canvas.height);
        requireBlurFilter(cache.blurred.context, Math.max(0.01, 3.2 * displayScale));
        cache.blurred.context.drawImage(cache.base.canvas, 0, 0);
        cache.blurred.context.filter = 'none';
        cache.soft = makeCanvas(context.canvas.width, context.canvas.height);
        cache.mask = makeCanvas(context.canvas.width, context.canvas.height);
        cache.key = key;
      } catch (error) { disposePreviewCloneRetouchCache(cache); throw error; }
      finally {
        donor.canvas.width = donor.canvas.height = 0;
        working.canvas.width = working.canvas.height = 0;
      }
    }
    context.drawImage(cache.base.canvas, 0, 0);
    paintSelectiveSmoothing(context, cache.base.canvas, retouches, function (point) {
      return { x: (bounds.x + point.x * bounds.width) * dpr, y: (bounds.y + point.y * bounds.height) * dpr };
    }, Math.min(bounds.width, bounds.height) * dpr, 3.2 * Math.min(bounds.width * dpr / image.naturalWidth, bounds.height * dpr / image.naturalHeight), cache);
  }

  function paintOutputRetouches(canvas, context, options, source, originalWidth, originalHeight) {
    var retouches = options.annotations.filter(function (entry) { return entry.type === 'retouch'; });
    if (!retouches.length) return;
    var quarterTurn = options.rotation === 90 || options.rotation === 270;
    var paintWidth = quarterTurn ? canvas.height : canvas.width;
    var paintHeight = quarterTurn ? canvas.width : canvas.height;
    var lineScale = Math.min(originalWidth, originalHeight) * Math.min(paintWidth / source.width, paintHeight / source.height);
    paintSelectiveSmoothing(context, canvas, retouches, function (point) {
      var x = (point.x * originalWidth - source.x) / source.width * paintWidth;
      var y = (point.y * originalHeight - source.y) / source.height * paintHeight;
      if (options.rotation === 90) return { x: canvas.width - y, y: x };
      if (options.rotation === 180) return { x: canvas.width - x, y: canvas.height - y };
      if (options.rotation === 270) return { x: y, y: canvas.height - x };
      return { x: x, y: y };
    }, lineScale, 3.2);
  }

  function paintPreviewAnnotations(context, annotations, originalWidth, originalHeight, bounds) {
    var validated = normalizeAnnotations(annotations);
    var lineScale = Math.min(bounds.width, bounds.height);
    paintAnnotations(context, validated, function (point) {
      return { x: bounds.x + point.x * bounds.width, y: bounds.y + point.y * bounds.height };
    }, lineScale);
  }

  function paintOutputAnnotations(canvas, context, options, source, originalWidth, originalHeight) {
    if (!options.annotations.length) return;
    var quarterTurn = options.rotation === 90 || options.rotation === 270;
    var paintWidth = quarterTurn ? canvas.height : canvas.width;
    var paintHeight = quarterTurn ? canvas.width : canvas.height;
    context.save();
    if (options.rotation === 90) { context.translate(canvas.width, 0); context.rotate(Math.PI / 2); }
    else if (options.rotation === 180) { context.translate(canvas.width, canvas.height); context.rotate(Math.PI); }
    else if (options.rotation === 270) { context.translate(0, canvas.height); context.rotate(-Math.PI / 2); }
    paintAnnotations(context, options.annotations, function (point) {
      return {
        x: (point.x * originalWidth - source.x) / source.width * paintWidth,
        y: (point.y * originalHeight - source.y) / source.height * paintHeight
      };
    }, Math.min(originalWidth, originalHeight) * Math.min(paintWidth / source.width, paintHeight / source.height));
    context.restore();
  }

  function paintOutputRasterLayers(canvas, context, layers, source, originalWidth, originalHeight) {
    if (!layers.entries.length) return;
    var quarterTurn = layers.rotation === 90 || layers.rotation === 270;
    var paintWidth = quarterTurn ? canvas.height : canvas.width;
    var paintHeight = quarterTurn ? canvas.width : canvas.height;
    context.save();
    context.filter = 'none';
    if (layers.rotation === 90) { context.translate(canvas.width, 0); context.rotate(Math.PI / 2); }
    else if (layers.rotation === 180) { context.translate(canvas.width, canvas.height); context.rotate(Math.PI); }
    else if (layers.rotation === 270) { context.translate(0, canvas.height); context.rotate(-Math.PI / 2); }
    layers.entries.forEach(function (entry) {
      context.globalAlpha = entry.opacity;
      context.drawImage(entry.bitmap,
        (entry.x * originalWidth - source.x) / source.width * paintWidth,
        (entry.y * originalHeight - source.y) / source.height * paintHeight,
        entry.width * originalWidth / source.width * paintWidth,
        entry.height * originalHeight / source.height * paintHeight);
    });
    context.restore();
  }

  async function sniffImage(blob, signal) {
    checkAbort(signal);
    var bytes = new Uint8Array(await blob.slice(0, 16).arrayBuffer());
    checkAbort(signal);
    if (bytes.length >= 8 && bytes[0] === 137 && bytes[1] === 80 && bytes[2] === 78 && bytes[3] === 71 &&
        bytes[4] === 13 && bytes[5] === 10 && bytes[6] === 26 && bytes[7] === 10) return 'image/png';
    if (bytes.length >= 3 && bytes[0] === 255 && bytes[1] === 216 && bytes[2] === 255) return 'image/jpeg';
    if (bytes.length >= 12 && bytes[0] === 82 && bytes[1] === 73 && bytes[2] === 70 && bytes[3] === 70 &&
        bytes[8] === 87 && bytes[9] === 69 && bytes[10] === 66 && bytes[11] === 80) return 'image/webp';
    throw studioError('UNSUPPORTED_FORMAT', 'Поддерживаются только изображения PNG, JPEG и WebP.');
  }

  function dimensionsAreUnsafe(width, height) {
    return width > MAX_INPUT_SIDE || height > MAX_INPUT_SIDE || width * height > MAX_INPUT_PIXELS;
  }

  // Reject obvious dimension bombs from headers before the browser decodes a
  // potentially enormous bitmap. The post-decode guard remains authoritative.
  async function inspectHeaderDimensions(blob, mimeType, signal) {
    var length = mimeType === 'image/jpeg' ? 1048576 : 32;
    var bytes = new Uint8Array(await blob.slice(0, length).arrayBuffer());
    checkAbort(signal);
    if (mimeType === 'image/png' && bytes.length >= 24) {
      var pngWidth = ((bytes[16] * 16777216) + (bytes[17] << 16) + (bytes[18] << 8) + bytes[19]) >>> 0;
      var pngHeight = ((bytes[20] * 16777216) + (bytes[21] << 16) + (bytes[22] << 8) + bytes[23]) >>> 0;
      return { width: pngWidth, height: pngHeight };
    }
    if (mimeType === 'image/webp' && bytes.length >= 30) {
      var chunk = String.fromCharCode(bytes[12], bytes[13], bytes[14], bytes[15]);
      if (chunk === 'VP8X') {
        if (bytes[20] & 2) throw studioError('ANIMATED_UNSUPPORTED', 'Анимированный WebP не является скриншотом. Выберите статичное изображение.');
        return {
          width: 1 + bytes[24] + (bytes[25] << 8) + (bytes[26] << 16),
          height: 1 + bytes[27] + (bytes[28] << 8) + (bytes[29] << 16)
        };
      }
      if (chunk === 'VP8 ' && bytes[23] === 157 && bytes[24] === 1 && bytes[25] === 42) {
        return { width: (bytes[26] | bytes[27] << 8) & 16383, height: (bytes[28] | bytes[29] << 8) & 16383 };
      }
      if (chunk === 'VP8L' && bytes[20] === 47) {
        return {
          width: 1 + bytes[21] + ((bytes[22] & 63) << 8),
          height: 1 + (bytes[22] >> 6) + (bytes[23] << 2) + ((bytes[24] & 15) << 10)
        };
      }
    }
    if (mimeType === 'image/jpeg') {
      var i = 2;
      while (i + 8 < bytes.length) {
        if (bytes[i] !== 255) { i++; continue; }
        while (bytes[i] === 255) i++;
        var marker = bytes[i++];
        if (marker === 217 || marker === 218) break;
        if (marker === 1 || marker >= 208 && marker <= 216) continue;
        if (i + 2 > bytes.length) break;
        var segmentLength = bytes[i] << 8 | bytes[i+1];
        if (segmentLength < 2 || i + segmentLength > bytes.length) break;
        if ([192,193,194,195,197,198,199,201,202,203,205,206,207].indexOf(marker) >= 0 && segmentLength >= 7) {
          return { width: bytes[i+5] << 8 | bytes[i+6], height: bytes[i+3] << 8 | bytes[i+4] };
        }
        i += segmentLength;
      }
    }
    return null;
  }

  function filterString(options) {
    var base = PRESETS[options.preset];
    var brightness = Math.max(0, 100 + base.brightness + options.brightness);
    var contrast = Math.max(0, 100 + base.contrast + options.contrast);
    var saturation = Math.max(0, 100 + base.saturation + options.saturation);
    return 'brightness(' + brightness + '%) contrast(' + contrast + '%) saturate(' + saturation + '%)' +
      (base.extra ? ' ' + base.extra : '');
  }

  function hasVisualFilter(options) {
    return options.preset !== 'none' && options.preset !== 'original' ||
      options.brightness !== 0 || options.contrast !== 0 || options.saturation !== 0;
  }

  function filterCss(rawOptions) {
    // Raster resources are resolved only for export; CSS color preview needs
    // the base-image settings, not the UI's in-memory transform descriptors.
    return filterString(normalizeOptions(Object.assign({}, rawOptions, { rasterLayers: [] })));
  }

  function makeCanvas(width, height) {
    var canvas = document.createElement('canvas');
    canvas.width = width;
    canvas.height = height;
    var context = canvas.getContext('2d', { alpha: true, willReadFrequently: false });
    if (!context) throw studioError('UNSUPPORTED_BROWSER', 'Браузер не смог создать холст для изображения.');
    return { canvas: canvas, context: context };
  }

  function renderImage(canvas, context, bitmap, source, options) {
    context.clearRect(0, 0, canvas.width, canvas.height);
    if (hasVisualFilter(options) && !('filter' in context)) {
      throw studioError('FILTER_UNSUPPORTED', 'Этот браузер не поддерживает фильтры Canvas.');
    }
    context.imageSmoothingEnabled = true;
    context.imageSmoothingQuality = 'high';
    context.filter = filterString(options);
    context.save();
    if (options.rotation === 90) {
      context.translate(canvas.width, 0);
      context.rotate(Math.PI / 2);
      context.drawImage(bitmap, source.x, source.y, source.width, source.height, 0, 0, canvas.height, canvas.width);
    } else if (options.rotation === 180) {
      context.translate(canvas.width, canvas.height);
      context.rotate(Math.PI);
      context.drawImage(bitmap, source.x, source.y, source.width, source.height, 0, 0, canvas.width, canvas.height);
    } else if (options.rotation === 270) {
      context.translate(0, canvas.height);
      context.rotate(-Math.PI / 2);
      context.drawImage(bitmap, source.x, source.y, source.width, source.height, 0, 0, canvas.height, canvas.width);
    } else {
      context.drawImage(bitmap, source.x, source.y, source.width, source.height, 0, 0, canvas.width, canvas.height);
    }
    context.restore();
    context.filter = 'none';
    if (options.smoothing > 0) {
      if (canvas.width * canvas.height > MAX_SMOOTHING_PIXELS) {
        throw studioError('SMOOTHING_TOO_LARGE', 'Сглаживание доступно для изображения до 12 Мп. Сначала уменьшите исходный файл.');
      }
      // Deliberately mild and off by default: screenshots often contain small text.
      // Blend a subpixel blur over the sharp render, keeping edges legible.
      var copy = makeCanvas(canvas.width, canvas.height);
      try {
        copy.context.drawImage(canvas, 0, 0);
        context.save();
        context.globalAlpha = options.smoothing * 0.13;
        context.filter = 'blur(' + (options.smoothing * 0.35) + 'px)';
        context.drawImage(copy.canvas, 0, 0);
        context.restore();
      } finally { copy.canvas.width = 0; copy.canvas.height = 0; }
    }
  }

  // Only needed for explicit JPEG output from an alpha-capable source. Row tiles
  // avoid allocating an extra full-resolution ImageData for a large screenshot.
  function hasTransparentPixels(context, width, height, signal) {
    for (var y = 0; y < height; y += 32) {
      checkAbort(signal);
      var pixels = context.getImageData(0, y, width, Math.min(32, height - y)).data;
      for (var i = 3; i < pixels.length; i += 4) {
        if (pixels[i] !== 255) return true;
      }
    }
    return false;
  }

  function encode(canvas, mimeType, quality, signal) {
    checkAbort(signal);
    return new Promise(function (resolve, reject) {
      try {
        canvas.toBlob(function (blob) {
          if (signal && signal.aborted) return reject(abortError());
          if (!blob) return reject(studioError('ENCODE_FAILED', 'Не удалось закодировать изображение.'));
          if (blob.type !== mimeType) return reject(studioError('FORMAT_UNSUPPORTED', 'Браузер не поддерживает экспорт ' + mimeType + '.'));
          resolve(blob);
        }, mimeType, quality);
      } catch (error) {
        reject(studioError('ENCODE_FAILED', 'Ошибка кодирования изображения: ' + error.message));
      }
    });
  }

  async function tryLossy(canvas, mimeType, options, state) {
    var qualities = [0.98, 0.94, 0.90, 0.86, 0.78, 0.70];
    var tooLargeQuality = 1;
    var acceptable = null;
    var underMax = null;
    var smallest = Infinity;
    for (var i = 0; i < qualities.length; i++) {
      checkAbort(options.signal);
      var quality = qualities[i];
      emit(options.onProgress, { stage: 'encode', attempt: ++state.attempt, width: canvas.width, height: canvas.height, mimeType: mimeType, quality: quality });
      var blob = await encode(canvas, mimeType, quality, options.signal);
      smallest = Math.min(smallest, blob.size);
      if (!underMax && blob.size <= options.maxBytes) {
        underMax = { blob: blob, quality: quality, mimeType: mimeType };
      }
      if (blob.size <= options.targetBytes) {
        acceptable = { blob: blob, quality: quality, mimeType: mimeType };
        break;
      }
      tooLargeQuality = quality;
    }
    // 1.4 MB is a preference, not a reason to visibly lower quality: retain
    // an original-size high-quality result under the 1.5 MB hard cap.
    if (!acceptable) return {
      candidate: underMax && underMax.quality >= 0.84 ? underMax : null,
      underMax: underMax,
      smallest: smallest
    };
    // Find the highest quality at this resolution that still meets target.
    // Three probes provide ~0.01 precision without excessive encodes.
    var low = acceptable.quality;
    var high = tooLargeQuality;
    for (var probe = 0; probe < 3 && high - low > 0.015; probe++) {
      checkAbort(options.signal);
      var middle = (low + high) / 2;
      emit(options.onProgress, { stage: 'encode', attempt: ++state.attempt, width: canvas.width, height: canvas.height, mimeType: mimeType, quality: middle });
      var candidateBlob = await encode(canvas, mimeType, middle, options.signal);
      if (candidateBlob.size <= options.targetBytes) {
        low = middle;
        acceptable = { blob: candidateBlob, quality: middle, mimeType: mimeType };
      } else {
        high = middle;
      }
    }
    var chosen = underMax && underMax.quality - acceptable.quality > 0.05 ? underMax : acceptable;
    return { candidate: chosen, underMax: underMax, smallest: smallest };
  }

  function finish(candidate, source, originalWidth, originalHeight, geometry, options) {
    if (!candidate.blob || candidate.blob.size > options.maxBytes || candidate.blob.size > HARD_MAX_BYTES) {
      throw studioError('LIMIT_UNREACHABLE', 'Результат превышает предел 1,5 МБ.');
    }
    var width = candidate.width;
    var height = candidate.height;
    var format = candidate.mimeType.slice('image/'.length);
    var result = {
      blob: candidate.blob,
      bytes: candidate.blob.size,
      mimeType: candidate.mimeType,
      format: format,
      width: width,
      height: height,
      originalWidth: originalWidth,
      originalHeight: originalHeight,
      originalBytes: source.size,
      quality: candidate.quality,
      downscaled: width < geometry.width || height < geometry.height,
      scale: Math.min(width / geometry.width, height / geometry.height),
      cropped: !!options.crop,
      rotation: options.rotation,
      warnings: []
    };
    if (result.downscaled) result.warnings.push('Изображение уменьшено для ограничения размера файла.');
    if (options.smoothing) result.warnings.push('Сглаживание может смягчить мелкий текст. Сравните результат с оригиналом.');
    if (options.annotations.some(function (entry) { return entry.type === 'retouch'; })) result.warnings.push('Кисть мягко сглаживает мазок и его край; текст в этой области может смягчиться.');
    if (options.annotations.some(function (entry) { return entry.type === 'clone'; })) result.warnings.push('Штамп копирует существующие пиксели, но не восстанавливает отсутствующие детали автоматически.');
    if (result.bytes > options.targetBytes) result.warnings.push('Целевой размер не достигнут, но файл меньше жёсткого лимита.');
    emit(options.onProgress, { stage: 'done', width: width, height: height, bytes: result.bytes, mimeType: candidate.mimeType });
    return result;
  }

  /**
   * Process a PNG/JPEG/WebP File or Blob in this browser. Always re-encodes via
   * Canvas, stripping source metadata (including EXIF). No fetch/upload occurs.
   * @returns {Promise<{blob:Blob,bytes:number,mimeType:string,format:string,width:number,height:number,
   * originalWidth:number,originalHeight:number,originalBytes:number,quality:number|null,downscaled:boolean,
   * scale:number,warnings:string[]}>}
   */
  async function processImageFile(file, rawOptions) {
    var options = normalizeOptions(rawOptions);
    checkAbort(options.signal);
    if (typeof Blob === 'undefined' || !(file instanceof Blob) || !file.size) {
      throw studioError('INVALID_FILE', 'Выберите непустой файл изображения.');
    }
    if (file.size > MAX_INPUT_BYTES) {
      throw studioError('IMAGE_TOO_LARGE', 'Исходный файл превышает безопасный предел 100 МБ.');
    }
    if (typeof document === 'undefined' || typeof createImageBitmap !== 'function') {
      throw studioError('UNSUPPORTED_BROWSER', 'Для обработки нужен современный браузер с Canvas и createImageBitmap.');
    }
    var inputMimeType = await sniffImage(file, options.signal);
    var declaredDimensions = await inspectHeaderDimensions(file, inputMimeType, options.signal);
    if (declaredDimensions && dimensionsAreUnsafe(declaredDimensions.width, declaredDimensions.height)) {
      throw studioError('IMAGE_TOO_LARGE', 'Размер изображения превышает безопасный предел: 16 384 пикселей по стороне или 48 Мп.');
    }
    emit(options.onProgress, { stage: 'decode', bytes: file.size, mimeType: inputMimeType });
    var bitmap;
    var cloneSurface;
    var rasterBitmaps = [];
    var canvas;
    try {
      try {
        bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' });
      } catch (error) {
        checkAbort(options.signal);
        throw studioError('DECODE_FAILED', 'Браузер не смог открыть изображение: ' + error.message);
      }
      checkAbort(options.signal);
      var originalWidth = bitmap.width;
      var originalHeight = bitmap.height;
      if (!originalWidth || !originalHeight) throw studioError('DECODE_FAILED', 'Изображение имеет неверные размеры.');
      if (dimensionsAreUnsafe(originalWidth, originalHeight)) {
        throw studioError('IMAGE_TOO_LARGE', 'Размер изображения превышает безопасный предел: 16 384 пикселей по стороне или 48 Мп.');
      }
      var renderSource = bitmap;
      var cloneStrokes = options.annotations.filter(function (entry) { return entry.type === 'clone'; });
      if (cloneStrokes.length) {
        if (originalWidth * originalHeight > MAX_CLONE_PIXELS) {
          throw studioError('CLONE_TOO_LARGE', 'Штамп доступен для исходника до 4 Мп. Выберите изображение меньшего размера.');
        }
        cloneSurface = makeCanvas(originalWidth, originalHeight);
        cloneSurface.context.drawImage(bitmap, 0, 0);
        paintCloneStrokes(cloneSurface.context, bitmap, cloneStrokes, function (point) {
          return { x: point.x * originalWidth, y: point.y * originalHeight };
        }, Math.min(originalWidth, originalHeight));
        renderSource = cloneSurface.canvas;
      }
      var rasterPixels = 0;
      for (var rasterIndex = 0; rasterIndex < options.rasterLayers.length; rasterIndex++) {
        checkAbort(options.signal);
        var raster = options.rasterLayers[rasterIndex];
        var rasterMime = await sniffImage(raster.blob, options.signal);
        var rasterHeader = await inspectHeaderDimensions(raster.blob, rasterMime, options.signal);
        if (rasterHeader && (rasterHeader.width > 8192 || rasterHeader.height > 8192 ||
            rasterHeader.width * rasterHeader.height > MAX_RASTER_PIXELS)) {
          throw studioError('RASTER_LIMIT', 'Слой превышает предел 8 Мп или 8192 пикселей по стороне.');
        }
        var rasterBitmap;
        try { rasterBitmap = await createImageBitmap(raster.blob, { imageOrientation: 'from-image' }); }
        catch (_) { throw studioError('DECODE_FAILED', 'Не удалось открыть дополнительное изображение.'); }
        rasterPixels += rasterBitmap.width * rasterBitmap.height;
        if (!rasterBitmap.width || !rasterBitmap.height || rasterBitmap.width > 8192 || rasterBitmap.height > 8192 ||
            rasterBitmap.width * rasterBitmap.height > MAX_RASTER_PIXELS || rasterPixels > MAX_RASTER_TOTAL_PIXELS) {
          if (typeof rasterBitmap.close === 'function') rasterBitmap.close();
          throw studioError('RASTER_LIMIT', 'Суммарный размер слоёв превышает безопасный предел 24 Мп.');
        }
        rasterBitmaps.push(Object.assign({}, raster, { bitmap: rasterBitmap }));
      }
      var crop = options.crop || { x: 0, y: 0, width: 1, height: 1 };
      var source = {
        x: Math.floor(crop.x * originalWidth),
        y: Math.floor(crop.y * originalHeight),
        width: Math.max(1, Math.round(crop.width * originalWidth)),
        height: Math.max(1, Math.round(crop.height * originalHeight))
      };
      source.width = Math.min(source.width, originalWidth - source.x);
      source.height = Math.min(source.height, originalHeight - source.y);
      var quarterTurn = options.rotation === 90 || options.rotation === 270;
      var geometry = { width: quarterTurn ? source.height : source.width, height: quarterTurn ? source.width : source.height };
      var scale = 1;
      var bestUnderMax = null;
      var state = { attempt: 0 };
      for (var round = 0; round < 16; round++) {
        checkAbort(options.signal);
        var width = Math.max(1, Math.round(geometry.width * scale));
        var height = Math.max(1, Math.round(geometry.height * scale));
        var surface = makeCanvas(width, height);
        canvas = surface.canvas;
        renderImage(canvas, surface.context, renderSource, source, options);
        paintOutputRetouches(canvas, surface.context, options, source, originalWidth, originalHeight);
        paintOutputRasterLayers(canvas, surface.context, { entries: rasterBitmaps, rotation: options.rotation }, source, originalWidth, originalHeight);
        paintOutputAnnotations(canvas, surface.context, options, source, originalWidth, originalHeight);
        emit(options.onProgress, { stage: 'filter', width: width, height: height });
        var formats = options.outputFormat === 'auto'
          ? (inputMimeType === 'image/jpeg' ? ['image/webp', 'image/jpeg'] : ['image/png', 'image/webp'])
          : ['image/' + options.outputFormat];
        if (options.outputFormat === 'jpeg' && inputMimeType !== 'image/jpeg' &&
            hasTransparentPixels(surface.context, width, height, options.signal)) {
          throw studioError('TRANSPARENCY_UNSUPPORTED', 'JPEG не сохраняет прозрачность. Выберите WebP или PNG.');
        }
        var smallest = Infinity;
        var losslessUnderMax = null;
        for (var f = 0; f < formats.length; f++) {
          var mimeType = formats[f];
          try {
            if (mimeType === 'image/png') {
              emit(options.onProgress, { stage: 'encode', attempt: ++state.attempt, width: width, height: height, mimeType: mimeType, quality: null });
              var png = await encode(canvas, mimeType, undefined, options.signal);
              smallest = Math.min(smallest, png.size);
              if (png.size <= options.targetBytes) return finish({ blob: png, mimeType: mimeType, quality: null, width: width, height: height }, file, originalWidth, originalHeight, geometry, options);
              if (png.size <= options.maxBytes && (!bestUnderMax || width * height > bestUnderMax.width * bestUnderMax.height)) {
                bestUnderMax = { blob: png, mimeType: mimeType, quality: null, width: width, height: height };
                losslessUnderMax = bestUnderMax;
              }
            } else {
              var lossy = await tryLossy(canvas, mimeType, options, state);
              smallest = Math.min(smallest, lossy.smallest);
              if (lossy.underMax && (!bestUnderMax || width * height > bestUnderMax.width * bestUnderMax.height)) {
                lossy.underMax.width = width;
                lossy.underMax.height = height;
                bestUnderMax = lossy.underMax;
              }
              if (lossy.candidate) {
                lossy.candidate.width = width;
                lossy.candidate.height = height;
                if (losslessUnderMax && lossy.candidate.quality < 0.92) {
                  return finish(losslessUnderMax, file, originalWidth, originalHeight, geometry, options);
                }
                return finish(lossy.candidate, file, originalWidth, originalHeight, geometry, options);
              }
            }
          } catch (error) {
            if (error && (error.code === 'FORMAT_UNSUPPORTED' || error.code === 'ENCODE_FAILED') && formats.length > 1) {
              continue; // Try the other browser encoder (auto mode only).
            }
            throw error;
          }
        }
        if (losslessUnderMax) return finish(losslessUnderMax, file, originalWidth, originalHeight, geometry, options);
        canvas.width = 0;
        canvas.height = 0;
        canvas = null;
        if (Math.min(width, height) <= MIN_OUTPUT_SIDE || (width <= 320 && height <= 320)) break;
        var factor = Number.isFinite(smallest) ? Math.sqrt(options.targetBytes / smallest) * 0.94 : 0.7;
        factor = Math.min(0.88, Math.max(0.45, factor));
        scale *= factor;
      }
      if (bestUnderMax) return finish(bestUnderMax, file, originalWidth, originalHeight, geometry, options);
      throw studioError('LIMIT_UNREACHABLE', 'Не удалось сохранить изображение в пределах 1,5 МБ. Попробуйте другой формат.');
    } finally {
      if (canvas) { canvas.width = 0; canvas.height = 0; }
      if (cloneSurface) { cloneSurface.canvas.width = 0; cloneSurface.canvas.height = 0; }
      if (bitmap && typeof bitmap.close === 'function') bitmap.close();
      rasterBitmaps.forEach(function (entry) { if (typeof entry.bitmap.close === 'function') entry.bitmap.close(); });
    }
  }

  async function inspectRasterFile(blob) {
    if (!(blob instanceof Blob) || !blob.size || blob.size > MAX_RASTER_FILE_BYTES || typeof createImageBitmap !== 'function') {
      throw studioError('RASTER_LIMIT', 'Дополнительное изображение должно быть не больше 12 МБ.');
    }
    var mimeType = await sniffImage(blob);
    var header = await inspectHeaderDimensions(blob, mimeType);
    if (header && (header.width > 8192 || header.height > 8192 || header.width * header.height > MAX_RASTER_PIXELS)) {
      throw studioError('RASTER_LIMIT', 'Слой превышает предел 8 Мп или 8192 пикселей по стороне.');
    }
    var bitmap;
    try { bitmap = await createImageBitmap(blob, { imageOrientation: 'from-image' }); }
    catch (_) { throw studioError('DECODE_FAILED', 'Не удалось открыть дополнительное изображение.'); }
    try {
      if (!bitmap.width || !bitmap.height || bitmap.width > 8192 || bitmap.height > 8192 ||
          bitmap.width * bitmap.height > MAX_RASTER_PIXELS) {
        throw studioError('RASTER_LIMIT', 'Слой превышает предел 8 Мп или 8192 пикселей по стороне.');
      }
      return { width: bitmap.width, height: bitmap.height, mimeType: mimeType };
    } finally { if (typeof bitmap.close === 'function') bitmap.close(); }
  }

  return Object.freeze({
    processImageFile: processImageFile,
    inspectRasterFile: inspectRasterFile,
    filterCss: filterCss,
    paintPreviewAnnotations: paintPreviewAnnotations,
    paintPreviewClones: paintPreviewClones,
    disposePreviewCloneCache: disposePreviewCloneCache,
    paintPreviewRetouches: paintPreviewRetouches,
    disposePreviewRetouchCache: disposePreviewRetouchCache,
    paintPreviewCloneRetouches: paintPreviewCloneRetouches,
    disposePreviewCloneRetouchCache: disposePreviewCloneRetouchCache,
    supportsSelectiveSmoothing: supportsSelectiveSmoothing,
    presets: Object.freeze(['original', 'enhance', 'vivid', 'warm', 'cool', 'monochrome', 'soft']),
    maxBytes: HARD_MAX_BYTES,
    targetBytes: DEFAULT_TARGET_BYTES
  });
}());

export default marketStudioCore;
