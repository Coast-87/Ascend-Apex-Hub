import { apiFetch, byId, el, state } from './api.js?v=32';

const minute = 60_000;
const defaultCity = 'shenzhen';

// All supported cities use Beijing time. The browser may be in another zone.
export function clockAt(timestamp) {
  const time = new Date(timestamp + 8 * 60 * minute);
  const hour = time.getUTCHours();
  const scene = hour >= 6 && hour < 18 ? 'day' : 'night';
  return {
    date: `${time.getUTCMonth() + 1} 月 ${time.getUTCDate()} 日`,
    day: time.toISOString().slice(0, 10),
    weekday: '星期' + '日一二三四五六'[time.getUTCDay()],
    time: time.toISOString().slice(11, 16),
    scene,
    greeting: scene === 'night' ? '晚上好' : hour < 11 ? '早上好' : hour < 14 ? '中午好' : '下午好',
  };
}

export function weatherIcon(kind, theme) {
  if (kind === 'storm' || kind === 'rain') return 'rain';
  if (kind === 'snow' || kind === 'fog') return kind;
  return theme === 'dark' ? 'night' : 'day';
}

export function nextSceneChange(timestamp) {
  // Midnight is inside the same night scene. Boundaries are 06:00 and 18:00 CST.
  const period = 12 * 60 * minute;
  return timestamp + period - ((timestamp + 2 * 60 * minute) % period);
}

export function initWelcomeClock(applyTheme) {
  let clockOffset = 0;
  let forecast;
  let city, userKey, override;
  let nextFetch = 0;
  let activeRequest;
  let timer;
  const picker = byId('aw-city');
  const screen = byId('view-welcome');
  const now = () => Date.now() + clockOffset;

  function paintClock() {
    const clock = clockAt(now());
    // Keep the server's greeting for its time slot, then advance even if offline.
    const slot = forecast && clockAt(Date.parse(forecast.now));
    const sameSlot = slot?.day === clock.day && slot.greeting === clock.greeting;
    byId('aw-greeting').textContent = sameSlot ? forecast.greeting : clock.greeting;
    byId('aw-date').textContent = clock.date;
    byId('aw-weekday').textContent = clock.weekday;
    byId('aw-time').textContent = clock.time;

    const scene = sameSlot ? forecast.scene : clock.scene;
    if (override && now() >= override.until) override = null;
    const theme = override?.theme || (scene === 'night' ? 'dark' : 'light');
    applyTheme(theme);
    const weather = forecast?.weather;
    if (weather) {
      const icon = weatherIcon(weather.kind, theme);
      const image = byId('aw-weather-icon');
      const path = '/manage/assets/welcome/' + icon + '.svg';
      if (image.getAttribute('src') !== path) image.src = path;
    }
  }

  function paintWeather(loading = false) {
    const weather = forecast?.weather;
    const degrees = (n) => Math.round(n) + '°';
    byId('aw-cityname').textContent = picker.selectedOptions[0]?.textContent || '天气';
    byId('aw-temp').textContent = weather ? degrees(weather.temperature) : '—';
    byId('aw-kind').textContent = weather
      ? weather.condition + (weather.stale ? '（缓存）' : '')
      : loading
        ? '正在获取天气…'
        : '天气暂不可用';
    byId('aw-dot').hidden = !weather;
    byId('aw-range').textContent = weather
      ? degrees(weather.low) + ' ~ ' + degrees(weather.high)
      : '';
    byId('aw-weather-icon').hidden = !weather;
    screen.dataset.rain = ['rain', 'storm'].includes(weather?.kind) ? '1' : '0';
    const source = byId('aw-source');
    source.replaceChildren();
    if (weather) {
      const a = el('a', '', weather.source);
      a.href = 'https://open-meteo.com/';
      a.target = '_blank';
      a.rel = 'noopener noreferrer';
      source.append('天气 ' + clockAt(Date.parse(weather.observed_at)).time + ' · ', a);
    } else if (!loading) {
      const retry = el('button', 'aw-more', '重新获取天气');
      retry.addEventListener('click', () => tick(true));
      source.append(retry);
    }
  }

  async function fetchWeather() {
    const request = new AbortController();
    activeRequest = request;
    const current = () => request === activeRequest;
    if (!forecast) paintWeather(true);
    try {
      const data = await apiFetch(`/api/v1/welcome?city=${encodeURIComponent(city)}`, {
        signal: request.signal,
      });
      if (!current()) return;
      clockOffset = Date.parse(data.now) - Date.now();
      forecast = data;
      picker.replaceChildren(...data.cities.map((c) => new Option(c.name, c.id)));
      picker.value = data.city;
      picker.disabled = false;
      try {
        localStorage.setItem(userKey, data.city);
      } catch {
        /* storage disabled */
      }
    } catch (error) {
      if (!current()) return;
      forecast = null;
      if (error.status === 422 && city !== defaultCity) {
        city = defaultCity;
        return fetchWeather();
      }
    } finally {
      if (current()) {
        activeRequest = null;
        nextFetch = Date.now() + (forecast?.weather && !forecast.weather.stale ? 10 : 1) * minute;
        tick();
        paintWeather();
      }
    }
  }

  function tick(force = false) {
    clearTimeout(timer);
    if (state.activeView !== 'welcome' || document.hidden) return;
    const expired =
      forecast &&
      (clockAt(Date.parse(forecast.now)).day !== clockAt(now()).day ||
        now() - Date.parse(forecast.weather?.observed_at) > 60 * minute);
    if (expired) forecast = null;
    paintClock();
    timer = setTimeout(tick, minute - (now() % minute) + 25);
    if (!activeRequest && (expired || force || Date.now() >= nextFetch)) void fetchWeather();
  }

  function stop() {
    clearTimeout(timer);
    if (activeRequest) nextFetch = 0;
    activeRequest?.abort();
    activeRequest = null;
  }

  picker.addEventListener('change', () => {
    stop();
    city = picker.value;
    forecast = null;
    nextFetch = 0;
    tick(true);
  });
  document.addEventListener('visibilitychange', () => {
    if (userKey && !document.hidden) tick();
  });

  return {
    stop,
    start(force) {
      const key = 'apex-weather-city:' + state.me.user.user_id;
      if (key !== userKey) {
        stop();
        userKey = key;
        forecast = null;
        city = defaultCity;
        try {
          city = localStorage.getItem(key) || defaultCity;
        } catch {
          /* use default */
        }
        nextFetch = 0;
      }
      tick(force);
    },
    toggle() {
      const theme = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
      override = { theme, until: nextSceneChange(now()) };
      paintClock();
    },
  };
}
