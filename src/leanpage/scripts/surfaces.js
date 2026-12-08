// Runs inside the profile closure in both Window and Worker realms.
// These are ordinary JS wrappers. They deliberately do not impersonate native toString().
{
  const mix = value => {
    value = Math.imul(value ^ (value >>> 16), 0x7feb352d);
    value = Math.imul(value ^ (value >>> 15), 0x846ca68b);
    return (value ^ (value >>> 16)) >>> 0;
  };
  let seed = p.entropy_seed >>> 0;
  if (p.partition_noise) {
    // WorkerLocation can wait for the creator while paused at startup.
    // The host obtains its origin from the target URL without touching that getter.
    for (const char of (p.worker ? p.origin : globalThis.location?.origin) ?? '')
      seed = mix(seed ^ char.charCodeAt(0));
  }
  const wrap = (proto, key, factory) => {
    if (!proto) return;
    const descriptor = Object.getOwnPropertyDescriptor(proto, key);
    if (!descriptor || typeof descriptor.value !== 'function') return;
    const replacement = factory(descriptor.value);
    Object.defineProperty(replacement, 'name', {value: descriptor.value.name, configurable: true});
    Object.defineProperty(replacement, 'length', {value: descriptor.value.length, configurable: true});
    Object.defineProperty(proto, key, {...descriptor, value: replacement});
  };
  const deny = () => Promise.reject(new DOMException('Denied by browser privacy settings', 'NotAllowedError'));
  if (p.keyboard_policy === 'block')
    wrap(globalThis.Keyboard?.prototype, 'getLayoutMap', () => function() { return deny(); });
  if (p.font_policy === 'block_local_access' && typeof globalThis.queryLocalFonts === 'function')
    wrap(globalThis, 'queryLocalFonts', () => function() { return deny(); });

  // Force a small, seed-selected subset of low bits. This is idempotent: repeated
  // reads, PNG exports and round trips do not accumulate fresh random noise.
  const pixels = (data, width, height, x0=0, y0=0, flipY=false) => {
    for (let row=0; row<height; row++) {
      const y = y0 + (flipY ? height - 1 - row : row);
      for (let col=0; col<width; col++) {
        const offset = (row * width + col) * 4;
        if (!data[offset+3]) continue;
        const key = mix(seed ^ Math.imul(x0+col, 0x1f123bb5) ^ Math.imul(y, 0x5f356495));
        if ((key & 31) !== 0) continue;
        const channel = (key >>> 5) % 3;
        data[offset+channel] = (data[offset+channel] & 254) | ((key >>> 8) & 1);
      }
    }
  };
  const contexts = new WeakMap();
  const canvasProto = globalThis.HTMLCanvasElement?.prototype;
  const offscreenProto = globalThis.OffscreenCanvas?.prototype;
  const native2D = new Map();
  for (const proto of [globalThis.CanvasRenderingContext2D?.prototype,
                       globalThis.OffscreenCanvasRenderingContext2D?.prototype]) {
    if (proto) native2D.set(proto, {get:proto.getImageData, put:proto.putImageData,
                                  draw:proto.drawImage});
  }
  for (const proto of (p.canvas_noise || p.webgl_noise) ? [canvasProto, offscreenProto] : []) {
    wrap(proto, 'getContext', original => function(...args) {
      const context = Reflect.apply(original, this, args);
      if (context) contexts.set(this, {context, kind:String(args[0]).toLowerCase()});
      return context;
    });
  }
  const operations = context => {
    for (const [proto, methods] of native2D) if (proto.isPrototypeOf(context)) return methods;
    return null;
  };
  const maxPixels = 4194304;
  const prepare2D = context => {
    const {width, height} = context.canvas;
    if (!width || !height || width * height > maxPixels) return;
    const methods = operations(context);
    const image = methods.get.call(context, 0, 0, width, height);
    pixels(image.data, width, height);
    methods.put.call(context, image, 0, 0);
  };
  if (p.canvas_noise) {
    for (const proto of native2D.keys()) {
      wrap(proto, 'getImageData', original => function(...args) {
        // Validate receiver, coordinates and origin cleanliness before any write.
        const result = Reflect.apply(original, this, args);
        prepare2D(this);
        return Reflect.apply(original, this, args);
      });
    }
  }
  const exportCanvas = canvas => {
    const state = contexts.get(canvas);
    if (!state) return canvas;
    if (state.kind === '2d') {
      if (p.canvas_noise) prepare2D(state.context);
      return canvas;
    }
    if (!p.webgl_noise || !['webgl','webgl2','experimental-webgl'].includes(state.kind)) return canvas;
    if (!canvas.width || !canvas.height || canvas.width * canvas.height > maxPixels) return canvas;
    const clone = canvasProto?.isPrototypeOf(canvas)
      ? document.createElement('canvas') : new OffscreenCanvas(canvas.width, canvas.height);
    clone.width = canvas.width; clone.height = canvas.height;
    const context = clone.getContext('2d');
    const methods = operations(context);
    methods.draw.call(context, canvas, 0, 0);
    prepare2D(context);
    return clone;
  };
  if (p.canvas_noise || p.webgl_noise) {
    for (const proto of [canvasProto, offscreenProto]) {
      for (const method of ['toDataURL','toBlob','convertToBlob','transferToImageBitmap']) {
        wrap(proto, method, original => function(...args) {
          let target;
          try {target = exportCanvas(this);}
          catch (error) {
            if (method === 'convertToBlob') return Promise.reject(error);
            throw error;
          }
          return Reflect.apply(original, target, args);
        });
      }
    }
  }
  if (p.webgl_noise) {
    for (const proto of [globalThis.WebGLRenderingContext?.prototype,
                         globalThis.WebGL2RenderingContext?.prototype]) {
      wrap(proto, 'readPixels', original => function(...args) {
        const result = Reflect.apply(original, this, args);
        const [x,y,width,height,format,type,destination,dstOffset=0] = args;
        if (format === this.RGBA && type === this.UNSIGNED_BYTE &&
            [x,y,width,height,dstOffset].every(Number.isInteger) &&
            destination instanceof Uint8Array && width>0 && height>0 &&
            x>=0 && y>=0 && dstOffset>=0 && x+width<=this.drawingBufferWidth &&
            y+height<=this.drawingBufferHeight && width*height<=maxPixels &&
            !this.isContextLost() && !this.getParameter(this.FRAMEBUFFER_BINDING)) {
          const length = width * height * 4;
          if (destination.length >= dstOffset + length)
            pixels(destination.subarray(dstOffset, dstOffset+length), width, height,
                   x, this.drawingBufferHeight - y - height, true);
        }
        return result;
      });
    }
  }
  if (p.audio_noise) {
    const buffer = new ArrayBuffer(4), floats = new Float32Array(buffer), bits = new Uint32Array(buffer);
    const audioSamples = (samples, channel=0, offset=0) => {
      for (let index=0; index<samples.length; index++) {
        const key = mix(seed ^ Math.imul(index+offset, 0x1f123bb5) ^ Math.imul(channel+1, 0x5f356495));
        const value = samples[index];
        if ((key & 31) !== 0 || !Number.isFinite(value) || value === 0) continue;
        floats[0] = value;
        bits[0] = (bits[0] & 0xfffffffe) | ((key >>> 8) & 1);
        samples[index] = floats[0];
      }
    };
    const proto = globalThis.AudioBuffer?.prototype;
    const nativeGet = proto?.getChannelData;
    wrap(proto, 'getChannelData', original => function(channel) {
      const result = original.call(this, channel);
      audioSamples(result, Number(channel));
      return result;
    });
    wrap(proto, 'copyFromChannel', original => function(destination, channel, start=0) {
      // Run native validation first; only affect the valid channel's native buffer.
      const result = original.call(this, destination, channel, start);
      audioSamples(nativeGet.call(this, channel), Number(channel));
      original.call(this, destination, channel, start);
      return result;
    });
    for (const name of ['getFloatTimeDomainData','getFloatFrequencyData'])
      wrap(globalThis.AnalyserNode?.prototype, name, original => function(array) {
        const result = original.call(this, array);
        audioSamples(array);
        return result;
      });
  }
  if (p.math_noise) {
    const view = new DataView(new ArrayBuffer(8));
    for (const name of ['sin','cos','tan','acos','asin','atan','atan2','sinh','cosh',
                        'tanh','exp','expm1','log','log1p','log2','log10','pow']) {
      wrap(Math, name, original => function(...args) {
        const result = Reflect.apply(original, Math, args);
        if (!Number.isFinite(result) || result === 0 || Number.isInteger(result)) return result;
        view.setFloat64(0, result);
        const key = mix(seed ^ view.getUint32(0) ^ view.getUint32(4) ^ name.charCodeAt(0));
        // Set one least-significant mantissa bit; do not alter random(), constants,
        // integers, domains, NaN or infinities. Still opt-in: numerical code can notice.
        view.setUint32(4, (view.getUint32(4) & 0xfffffffe) | (key & 1));
        return view.getFloat64(0);
      });
    }
  }
}
