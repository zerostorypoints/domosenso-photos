export function timeLabels(now, timeZone, locale) {
  const time = new Intl.DateTimeFormat(locale, {timeZone, hour:'2-digit', minute:'2-digit', hourCycle:'h23'}).format(now);
  const date = new Intl.DateTimeFormat(locale, {timeZone, weekday:'long', month:'long', day:'numeric'}).format(now);
  return {time, date};
}

export function photoUrl(entity) {
  const path = entity?.attributes?.entity_picture;
  if (!path?.startsWith('/api/image_proxy/') || ['unavailable', 'unknown'].includes(entity.state)) return null;
  return path + (path.includes('?') ? '&' : '?') + 'v=' + encodeURIComponent(entity.state);
}

if (typeof customElements !== 'undefined' && !customElements.get('domosenso-photo-clock')) {
  customElements.define('domosenso-photo-clock', class extends HTMLElement {
    constructor() {
      super();
      const root = this.attachShadow({mode:'open'});
      root.innerHTML = `
      <style>
        :host{display:block;height:100dvh;position:relative;overflow:hidden;background:#142b30;color:#fff}
        .landscape,.slide,.blur,img,.shade{position:absolute;inset:0;width:100%;height:100%}
        .landscape{background:radial-gradient(circle at 72% 34%,#ffeabe 0 5.4%,#ffc49166 5.6%,transparent 22%),linear-gradient(170deg,#688592,#f0c7a5 49%,#59817d 78%)}
        svg{position:absolute;bottom:0;width:100%;height:74%}
        .slide{opacity:0;transition:opacity 1.3s;background:#101719;overflow:hidden}
        .on{opacity:1}
        img{object-fit:contain}
        .blur{object-fit:cover;transform:scale(1.18);filter:blur(4vmin) brightness(.59)}
        .shade{background:radial-gradient(ellipse 70% 36% at 0 100%,#000a,transparent)}
        .clock{position:absolute;bottom:5.4vmin;left:5.8vmin;font-family:system-ui,sans-serif;
          text-shadow:0 .06em .3em #0007;transition:all .8s}
        time{font-size:clamp(42px,9.5vmin,124px);line-height:1;font-weight:400;letter-spacing:-.045em;
          font-variant-numeric:tabular-nums}
        .date{font-size:clamp(18px,3.25vmin,44px);margin-top:.4em;letter-spacing:.012em}
        .date::first-letter{text-transform:uppercase}
        :host(:not(.ready)) .clock{left:9vw;bottom:40%;color:#fcfaf3}
        :host(:not(.ready)) time{font-size:19vmin}
        :host(:not(.ready)) .date{font-size:4.6vmin}
        @media (prefers-reduced-motion:reduce){.slide,.clock{transition:none}}
      </style>
      <div class="landscape"><svg viewBox="0 0 1000 500" preserveAspectRatio="none" aria-hidden="true">
        <path fill="#8c9992" d="M0 144Q163 52 333 130T650 173T1000 118V500H0Z"/>
        <path fill="#5a7f7b" d="M0 197Q181 110 422 208T817 213T1000 171V500H0Z"/>
        <path fill="#345d5d" d="M0 240Q86 198 263 253T570 301T802 247T1000 223V500H0Z"/>
        <path fill="#234646" d="M0 275Q170 232 361 317T764 349T1000 291V500H0Z"/>
        <path fill="#153439" d="M0 370Q118 321 313 387T671 401T1000 363V500H0Z"/>
      </svg></div>
      <div class="slide"><img class="blur" alt=""><img alt=""></div>
      <div class="slide"><img class="blur" alt=""><img alt=""></div>
      <div class="shade"></div><div class="clock"><time></time><div class="date"></div></div>`;
      this.layers = [...root.querySelectorAll('.slide')];
      this.visible = 0;
    }
    setConfig(config) { this.config = config; }
    connectedCallback() { this.tick(); }
    disconnectedCallback() { clearTimeout(this.timer); }
    tick() {
      clearTimeout(this.timer);
      const now = new Date();
      const labels = timeLabels(now, this.zone, this.config?.locale || this.locale || 'en');
      this.shadowRoot.querySelector('time').textContent = labels.time;
      this.shadowRoot.querySelector('.date').textContent = labels.date;
      this.timer = setTimeout(() => this.tick(), 60100 - now.getTime() % 60000);
    }
    set hass(hass) {
      if (this.zone !== hass.config.time_zone || this.locale !== hass.language) {
        this.zone = hass.config.time_zone;
        this.locale = hass.language;
        this.tick();
      }
      const url = photoUrl(hass.states[this.config.entity]);
      if (this.url === url) return;
      this.url = url;
      if (!url) {
        this.layers.forEach(layer => layer.classList.remove('on'));
        this.classList.remove('ready');
        return;
      }
      const next = 1 - this.visible;
      const [blur, image] = this.layers[next].querySelectorAll('img');
      image.onload = () => {
        if (url !== this.url) return;
        blur.src = url;
        this.layers[this.visible].classList.remove('on');
        this.layers[next].classList.add('on');
        this.visible = next;
        this.classList.add('ready');
      };
      image.src = url;
    }
  });
}
