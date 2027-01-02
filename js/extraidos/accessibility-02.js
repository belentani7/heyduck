(() => {
  "use strict";
  const raiz = document.querySelector("[data-webgl-lab]");
  if (!raiz || raiz.dataset.ready === "1") return;
  raiz.dataset.ready = "1";

  const canvas = raiz.querySelector("canvas");
  const boton = raiz.querySelector("[data-webgl-toggle]");
  const reducir = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  const gl = canvas.getContext("webgl") || canvas.getContext("experimental-webgl");
  if (!gl || reducir) { canvas.hidden = true; return; }

  const vs = `attribute vec2 p; void main(){ gl_Position = vec4(p, 0.0, 1.0); }`;
  const fs = `
    precision mediump float;
    uniform vec2 u_res;
    uniform float u_t;
    void main() {
      vec2 uv = (gl_FragCoord.xy - 0.5 * u_res) / min(u_res.x, u_res.y);
      float d = length(uv);
      float ondas = sin(d * 14.0 - u_t * 1.6) * 0.5 + 0.5;
      float halo = smoothstep(0.75, 0.05, d);
      vec3 base = vec3(0.043, 0.039, 0.07);
      vec3 acento = vec3(0.66, 0.55, 0.98);
      vec3 color = base + acento * (ondas * 0.35 + halo * 0.45);
      gl_FragColor = vec4(color, 1.0);
    }`;

  const compilar = (tipo, fuente) => {
    const s = gl.createShader(tipo);
    gl.shaderSource(s, fuente); gl.compileShader(s);
    return gl.getShaderParameter(s, gl.COMPILE_STATUS) ? s : null;
  };
  const v = compilar(gl.VERTEX_SHADER, vs);
  const f = compilar(gl.FRAGMENT_SHADER, fs);
  if (!v || !f) { canvas.hidden = true; return; }

  const prog = gl.createProgram();
  gl.attachShader(prog, v); gl.attachShader(prog, f); gl.linkProgram(prog);
  if (!gl.getProgramParameter(prog, gl.LINK_STATUS)) { canvas.hidden = true; return; }
  gl.useProgram(prog);

  const buf = gl.createBuffer();
  gl.bindBuffer(gl.ARRAY_BUFFER, buf);
  gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1,-1, 3,-1, -1,3]), gl.STATIC_DRAW);
  const pos = gl.getAttribLocation(prog, "p");
  gl.enableVertexAttribArray(pos);
  gl.vertexAttribPointer(pos, 2, gl.FLOAT, false, 0, 0);

  const uRes = gl.getUniformLocation(prog, "u_res");
  const uT = gl.getUniformLocation(prog, "u_t");

  const ajustar = () => {
    const r = canvas.getBoundingClientRect();
    const dpr = Math.min(window.devicePixelRatio || 1, 2);
    canvas.width = Math.max(1, Math.round(r.width * dpr));
    canvas.height = Math.max(1, Math.round(r.height * dpr));
    gl.viewport(0, 0, canvas.width, canvas.height);
    gl.uniform2f(uRes, canvas.width, canvas.height);
  };
  ajustar();
  window.addEventListener("resize", ajustar, { passive: true });

  let t = 0, pausado = false, raf = 0;
  const pintar = () => {
    if (!pausado) t += 0.016;
    gl.uniform1f(uT, t);
    gl.drawArrays(gl.TRIANGLES, 0, 3);
    raf = requestAnimationFrame(pintar);
  };
  pintar();

  if (boton) {
    boton.addEventListener("click", () => {
      pausado = !pausado;
      boton.setAttribute("aria-pressed", String(pausado));
      boton.textContent = pausado ? "Reanudar animación" : "Pausar animación";
      if (pausado) { cancelAnimationFrame(raf); raf = 0; } else if (!raf) { pintar(); }
    });
  }
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) { cancelAnimationFrame(raf); raf = 0; }
    else if (!pausado && !raf) { pintar(); }
  });
})();
