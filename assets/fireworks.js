/* Quality canvas fireworks for game wins (~2.5s, runs on top, pointer-events: none). */
(function () {
  "use strict";

  function hexA(hex, a) {
    var h = String(hex || "#ffffff").replace("#", "");
    if (h.length === 3) h = h[0] + h[0] + h[1] + h[1] + h[2] + h[2];
    var r = parseInt(h.substring(0, 2), 16) || 255;
    var g = parseInt(h.substring(2, 4), 16) || 255;
    var b = parseInt(h.substring(4, 6), 16) || 255;
    return "rgba(" + r + "," + g + "," + b + "," + a + ")";
  }
  function rand(a, b) { return a + Math.random() * (b - a); }
  function pick(arr) { return arr[Math.floor(Math.random() * arr.length)]; }

  window.launchFireworks = function (opts) {
    try {
      opts = opts || {};
      var DURATION = Math.max(1600, Math.min(2800, opts.duration || 2400));
      var canvas = document.createElement("canvas");
      canvas.className = "fx-fireworks";
      canvas.style.cssText = "position:fixed;left:0;top:0;width:100vw;height:100vh;pointer-events:none;z-index:2147483000;";
      canvas.setAttribute("aria-hidden", "true");
      document.body.appendChild(canvas);
      var ctx = canvas.getContext("2d");
      if (!ctx) { canvas.remove(); return; }
      var dpr = Math.min(2, window.devicePixelRatio || 1);
      var W = 1, H = 1;

      function resize() {
        W = Math.max(320, window.innerWidth || 320);
        H = Math.max(240, window.innerHeight || 240);
        canvas.width = Math.round(W * dpr);
        canvas.height = Math.round(H * dpr);
        try { ctx.setTransform(dpr, 0, 0, dpr, 0, 0); } catch (e) {}
      }
      resize();

      var COLORS = ["#2ce5f6", "#fbbf24", "#f472b6", "#ffffff", "#a78bfa", "#4ade80", "#ff8a3d", "#60a5fa"];

      // Pure CSS glow flash behind the canvas first burst is handled on canvas.
      var rockets = [];
      var particles = [];
      var start = performance.now();
      var last = start;
      var nextLaunch = start + 20;
      var burstsDone = 0;
      var MAX_BURSTS = opts.bursts || 4;
      var finished = false;

      function burst(x, y, baseColor) {
        // white core flash
        particles.push({ flash: true, x: x, y: y, size: rand(14, 22), life: 0, max: 170 });
        var pattern = Math.floor(Math.random() * 3);
        var palette = [baseColor, "#ffffff"];
        if (Math.random() < 0.55) palette = [baseColor, pick(COLORS), "#ffffff"];
        var count = pattern === 0 ? 86 + Math.floor(Math.random() * 34)
                  : pattern === 1 ? 96 + Math.floor(Math.random() * 40)
                  : 72 + Math.floor(Math.random() * 28);
        for (var i = 0; i < count; i++) {
          var ang = (Math.PI * 2 * i) / count + rand(-0.05, 0.05);
          var speed;
          if (pattern === 0) speed = rand(4.1, 4.9);              // ring
          else if (pattern === 1) speed = Math.pow(Math.random(), 0.55) * 6.8 + 0.8; // peony
          else speed = (i % 2 === 0 ? rand(4.4, 5.2) : rand(2.1, 2.9)); // double ring
          var col = pattern === 2 ? ((i % 2 === 0) ? baseColor : pick(COLORS)) : pick(palette);
          particles.push({
            x: x, y: y,
            vx: Math.cos(ang) * speed,
            vy: Math.sin(ang) * speed,
            life: 0,
            max: rand(850, 1550),
            size: rand(1.35, 2.65),
            color: col,
            drag: 0.978,
            gravity: rand(0.045, 0.085),
            twinkle: Math.random() < 0.34,
            trail: []
          });
        }
        // fine glitter sparks (small bright dots that outlast)
        var glints = 18 + Math.floor(Math.random() * 14);
        for (var g = 0; g < glints; g++) {
          var ga = Math.random() * Math.PI * 2;
          var gs = rand(0.8, 4.6);
          particles.push({
            x: x + Math.cos(ga) * rand(2, 10),
            y: y + Math.sin(ga) * rand(2, 10),
            vx: Math.cos(ga) * gs,
            vy: Math.sin(ga) * gs,
            life: 0,
            max: rand(1100, 1900),
            size: rand(0.9, 1.6),
            color: pick(["#ffffff", baseColor, "#ffe9a8"]),
            drag: 0.972,
            gravity: rand(0.035, 0.065),
            twinkle: true,
            trail: []
          });
        }
      }

      function spawnRocket(now) {
        var sx = W * rand(0.12, 0.88);
        var sy = H + 12;
        var tx = Math.max(W * 0.08, Math.min(W * 0.92, sx + (W * 0.5 - sx) * rand(0.12, 0.5) + rand(-70, 70)));
        var ty = H * rand(0.15, 0.40);
        rockets.push({
          sx: sx, sy: sy, tx: tx, ty: ty,
          t0: now,
          dur: rand(430, 680),
          color: pick(COLORS),
          trail: []
        });
      }

      function frame(now) {
        if (finished) return;
        var elapsed = now - start;
        var dt = Math.min(34, Math.max(1, now - last));
        last = now;
        var f = dt / 16.667;

        ctx.clearRect(0, 0, W, H);
        ctx.globalAlpha = 1;

        if (now >= nextLaunch && elapsed < DURATION - 820 && burstsDone < MAX_BURSTS) {
          spawnRocket(now);
          burstsDone++;
          nextLaunch = now + rand(250, 470);
        }

        ctx.globalCompositeOperation = "lighter";

        // rockets
        for (var i = rockets.length - 1; i >= 0; i--) {
          var r = rockets[i];
          var p = Math.min(1, (now - r.t0) / r.dur);
          var ease = 1 - Math.pow(1 - p, 2.3);
          var rx = r.sx + (r.tx - r.sx) * ease;
          var ry = r.sy + (r.ty - r.sy) * ease + Math.sin(p * Math.PI) * -6;
          r.trail.push({ x: rx, y: ry });
          if (r.trail.length > 12) r.trail.shift();
          for (var k = 0; k < r.trail.length; k++) {
            var tp = r.trail[k];
            var ta = ((k + 1) / r.trail.length) * 0.75;
            ctx.fillStyle = "rgba(255,244,214," + (ta * 0.75) + ")";
            ctx.beginPath();
            ctx.arc(tp.x, tp.y, 0.7 + ta * 1.2, 0, Math.PI * 2);
            ctx.fill();
          }
          ctx.save();
          ctx.shadowColor = "#fff4d6";
          ctx.shadowBlur = 14;
          ctx.fillStyle = "#ffffff";
          ctx.beginPath();
          ctx.arc(rx, ry, 2.0, 0, Math.PI * 2);
          ctx.fill();
          ctx.restore();
          if (p >= 1) {
            burst(r.tx, r.ty, r.color);
            rockets.splice(i, 1);
          }
        }

        // particles
        for (var j = particles.length - 1; j >= 0; j--) {
          var q = particles[j];
          q.life += dt;
          if (q.flash) {
            if (q.life >= q.max) { particles.splice(j, 1); continue; }
            var fa = Math.max(0, 0.6 * (1 - q.life / q.max));
            var rad = q.size * 4.2;
            var grd = ctx.createRadialGradient(q.x, q.y, 0, q.x, q.y, rad);
            grd.addColorStop(0, "rgba(255,255,255," + fa + ")");
            grd.addColorStop(0.35, "rgba(255,240,200," + (fa * 0.45) + ")");
            grd.addColorStop(1, "rgba(255,255,255,0)");
            ctx.fillStyle = grd;
            ctx.beginPath();
            ctx.arc(q.x, q.y, rad, 0, Math.PI * 2);
            ctx.fill();
            continue;
          }
          if (q.life >= q.max) { particles.splice(j, 1); continue; }
          var ttl = 1 - q.life / q.max;
          q.vy += q.gravity * f;
          var dragPow = Math.pow(q.drag, f);
          q.vx *= dragPow;
          q.vy *= dragPow;
          q.x += q.vx * f;
          q.y += q.vy * f;
          q.trail.push({ x: q.x, y: q.y });
          if (q.trail.length > 6) q.trail.shift();

          var alpha = Math.max(0, Math.min(1, ttl * 1.4 + 0.1));
          var tw = q.twinkle ? (0.55 + 0.45 * Math.sin(now * 0.024 + q.x * 0.7 + q.y * 0.3)) : 1;

          // glowing trail line
          if (q.trail.length > 1) {
            ctx.save();
            ctx.globalAlpha = alpha * 0.45;
            ctx.strokeStyle = q.color;
            ctx.lineWidth = Math.max(0.6, q.size * 0.8);
            ctx.lineCap = "round";
            ctx.beginPath();
            var t0 = q.trail[0];
            ctx.moveTo(t0.x, t0.y);
            for (var m = 1; m < q.trail.length; m++) ctx.lineTo(q.trail[m].x, q.trail[m].y);
            ctx.stroke();
            ctx.restore();
          }
          var rr = q.size * (0.45 + 0.55 * ttl);
          // soft additive halo + bright core (no per-particle shadowBlur for smooth mobile fps)
          ctx.globalAlpha = alpha * tw * 0.22;
          ctx.fillStyle = q.color;
          ctx.beginPath();
          ctx.arc(q.x, q.y, rr * 2.7, 0, Math.PI * 2);
          ctx.fill();
          ctx.globalAlpha = alpha * tw;
          ctx.fillStyle = q.color;
          ctx.beginPath();
          ctx.arc(q.x, q.y, rr, 0, Math.PI * 2);
          ctx.fill();
          ctx.globalAlpha = alpha * tw * 0.85;
          ctx.fillStyle = "#ffffff";
          ctx.beginPath();
          ctx.arc(q.x, q.y, rr * 0.38, 0, Math.PI * 2);
          ctx.fill();
        }

        if (elapsed < DURATION && (rockets.length || burstsDone < MAX_BURSTS)) {
          requestAnimationFrame(frame);
        } else if (particles.length || rockets.length) {
          if (elapsed < DURATION + 950) requestAnimationFrame(frame);
          else finish();
        } else {
          finish();
        }
      }

      function finish() {
        if (finished) return;
        finished = true;
        try { canvas.remove(); } catch (e) {}
      }
      function onResize() { resize(); }
      window.addEventListener("resize", onResize);
      setTimeout(function () {
        window.removeEventListener("resize", onResize);
        finish();
      }, DURATION + 1200);

      requestAnimationFrame(frame);
    } catch (e) {
      // never break game UI
    }
  };
})();
