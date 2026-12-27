/**
 * Live-режим против стаб-бэкенда (frontend/e2e/stub_backend.py),
 * повторяющего wire-формат реальных сервисов: JWT-логин, CRUD кампаний
 * через FSM, аналитика, SHAP, A/B-эксперименты, управление пользователями.
 */
import {
  expect, test, type Page, type Request, type Response,
} from '@playwright/test';
import type { ChildProcess } from 'node:child_process';
import * as fs from 'node:fs/promises';
import {
  SIDEBAR_PAGES, STUB_USERS, collectErrors, fillWizardToReview, isoDay, loginAs,
  openNewCampaignWizard, ruDay, startStub, stopStub, stubApi, stubControl, unexpectedErrors,
} from './utils';

test.describe.configure({ mode: 'serial' });

let stub: ChildProcess;
let page: Page;
let errors: string[];
const refHits: { url: string; status: number }[] = [];
const kpiHits: { url: string; status: number }[] = [];
const apiCalls: string[] = [];   // «METHOD path» всех запросов к /api за сессию
const listQueries: string[] = [];  // query-строки GET /campaigns (список админки)

type StubState = {
  ml_limits_snapshot: { global_enabled: boolean };
  ml_limits_publishes: number;
};
const stubState = () => stubControl<StubState>('state');

test.beforeAll(async ({ browser }) => {
  stub = await startStub();
  page = await browser.newPage();
  errors = collectErrors(page);
  page.on('request', (r) => {
    const u = new URL(r.url());
    if (u.pathname.startsWith('/api/')) apiCalls.push(`${r.method()} ${u.pathname}`);
    if (u.pathname === '/api/campaigns/campaigns' && r.method() === 'GET') listQueries.push(u.search);
  });
  // Фаза 21/24: фиксируем обращения к справочникам и /kpis — часть уходит
  // на login/дашборд, поэтому слушатель ставим до перехода на страницу.
  page.on('response', (r) => {
    if (r.url().includes('/reference/')) {
      refHits.push({ url: r.url(), status: r.status() });
    }
    if (r.url().includes('/analytics/kpis')) {
      kpiHits.push({ url: r.url(), status: r.status() });
    }
  });
  await page.goto('/', { waitUntil: 'networkidle' });
});

test.afterAll(async () => {
  await page?.close();
  await stopStub(stub);
});

test('показывается страница логина; вход admin@bank.ru', async () => {
  await loginAs(page, STUB_USERS.admin);
  await expect(page.locator('aside').getByText('Дашборд')).toBeVisible();
  await expect(page.locator('header').getByText('LIVE API')).toBeVisible();
});

test('realtime-индикатор появляется после SSE stats-события', async () => {
  // стаб шлёт один stats-event через ~0.8с после подключения EventSource
  await expect(page.getByText(/обновлено \d+ с назад/)).toBeVisible({ timeout: 6000 });
});

for (const [key, label] of SIDEBAR_PAGES) {
  test(`страница «${label}» рендерится без ошибок`, async () => {
    await page.locator(`aside >> text=${label}`).first().click();
    await page.waitForTimeout(900);
    expect(errors, `console errors on ${key}`).toEqual([]);
  });
}

test('кампании приходят из API (5 из стаба, архивная скрыта), карточка открывается', async () => {
  await page.locator('aside >> text=Кампании').first().click();
  await expect(page.getByText(/^Все \(5\)/)).toBeVisible();
  await page.getByText(/Супермаркеты 5% \(live\)/).first().click();
  await expect(page.getByText('Освоение бюджета')).toBeVisible();
});

test('эффект кампании: доказанный прирост, погрешность и дашборд', async () => {
  const effect = page.getByTestId('campaign-effect');
  await expect(effect.getByText('+3,6 ₽ на 1 ₽')).toBeVisible();
  await expect(effect).toContainText('Дополнительных покупок на ₽134К (с вероятностью 95% — от ₽61К до ₽207К)');
  await expect(effect).toContainText('окупается, если банк зарабатывает на покупке больше 27,8%');
  await expect(effect).toContainText('Контрольная группа — 10% клиентов');
  // Разница меньше погрешности — не выдаётся за успех.
  await page.getByText(/Аптеки/).first().click();
  await expect(effect.getByText('не доказан')).toBeVisible();
  await expect(effect).toContainText('от −₽21К до ₽36К');
  await expect(effect).not.toContainText('окупается');

  await page.locator('aside >> text=Дашборд').first().click();
  await expect(page.getByText('Топ-5 активных кампаний по эффекту')).toBeVisible();
  await expect(page.getByText('+3,6 ₽ на 1 ₽')).toBeVisible();
  await expect(page.getByText(/ROI/)).toHaveCount(0);
  await page.locator('aside >> text=Кампании').first().click();
  await page.getByText(/Супермаркеты 5% \(live\)/).first().click();
});

test('пауза кампании проходит через PATCH /status', async () => {
  const pauseBtn = page.getByText('⏸').first();
  await expect(pauseBtn).toBeVisible();
  await pauseBtn.click();
  await expect(page.getByText('Кампания приостановлена')).toBeVisible();
});

test('бюджет на исходе: кампания работает, но новых предложений не делает', async () => {
  const stopped = page.getByTestId('campaign-offers-stopped');
  await page.getByText(/Аптеки 6% \(live\)/).first().click();
  await expect(page.getByText('⏸')).toHaveCount(0);
  await expect(stopped).toHaveCount(0); // на паузе предложений нет и так
  await page.getByText('▶').first().click();
  await expect(stopped).toContainText('Новых предложений больше нет');
  await expect(page.getByText('Бюджет на исходе')).toHaveCount(2); // карточка и подробности
  await page.getByText('⏸').first().click();
  await expect(stopped).toHaveCount(0);
});

test('ML-объяснения: ростер из /ml/customers + force plot (фаза 25)', async () => {
  await page.locator('aside >> text=ML-объяснения').first().click();
  // Левая панель заполняется реальными клиентами из /ml/customers.
  await expect(page.getByText('u-10293').first()).toBeVisible();
  // Первый клиент выбран автоматически → SHAP force plot из rec_api.
  await expect(page.getByText('Force plot — вклад факторов')).toBeVisible();
  // Расширенный контракт (фаза 25): уверенность модели с сервера.
  await expect(page.getByText('Уверенность модели')).toBeVisible();
  // «Ожидаемый ROI» был выдуман по ставке кэшбэка — его больше нет.
  await expect(page.getByText(/ROI/)).toHaveCount(0);
  // B51: SHAP из API — log-odds; на экране — п.п. вероятности (0.21 · Δp/Δlogit
  // при базе 18% и предсказании 78%), хвост вне топ-5 — отдельной строкой.
  await expect(page.getByText('+4.5 п.п.').first()).toBeVisible();
  await expect(page.getByText('+21.0%')).toHaveCount(0);
  await expect(page.getByText('Остальные признаки').first()).toBeVisible();
  await expect(page.getByText('+50.3 п.п.').first()).toBeVisible();
});

test('ML-объяснения: 404 для клиента не из feature store (фаза 25)', async () => {
  const input = page.locator('input[placeholder*="UUID"]');
  await input.fill('00000000-0000-0000-0000-000000000000');
  await page.getByText('Получить SHAP-объяснение').click();
  await expect(page.getByText(/не найден в feature store/).first()).toBeVisible();
});

// Ответ API подменяется в браузере: стабу незачем знать про каждый отказ.
/** Страница открывается при отвечающем 500 `path`; возвращает «починку». */
async function openWithFailure(label: string, path: string): Promise<() => Promise<void>> {
  const match = (u: URL) => u.pathname === `/api/campaigns${path}`;
  await page.route(match, r => r.fulfill({
    status: 500, contentType: 'application/json', body: '{"detail":"Internal Server Error"}',
  }));
  // Перезагрузка: кэш react-query прежних тестов скрыл бы ошибку.
  await page.reload();
  await page.locator(`aside >> text=${label}`).first().click();
  return () => page.unroute(match);
}
const retryLive = () => page.getByTestId('live-error').first()
  .getByRole('button', { name: 'Повторить' }).click();

test('ML-объяснения: ростер не загрузился → ошибка, а не демо-клиенты (B50)', async () => {
  const repair = await openWithFailure('ML-объяснения', '/ml/customers');
  try {
    await expect(page.getByText('Список клиентов не загрузился')).toBeVisible();
    await expect(page.getByText('Force plot — вклад факторов')).toHaveCount(0);
  } finally {
    await repair();
  }
  await retryLive();
  await expect(page.getByText('u-10293').first()).toBeVisible();
  await expect(page.getByText('Force plot — вклад факторов')).toBeVisible();
});

test('A/B: список не загрузился → ошибка, а не «экспериментов нет» (B10)', async () => {
  const repair = await openWithFailure('Эксперименты', '/experiments');
  try {
    await expect(page.getByText('Список экспериментов не загрузился')).toBeVisible();
    await expect(page.getByText(/Экспериментов пока нет/)).toHaveCount(0);
  } finally {
    await repair();
  }
  await retryLive();
  await expect(page.getByText('LightGBM vs SVD-baseline (ranking)').first()).toBeVisible();
});

test('ML-лимиты: пока не загружены — формы нет, дефолты не сохранить поверх БД (B10)', async () => {
  const repair = await openWithFailure('ML-лимиты', '/ml-limits');
  try {
    await expect(page.getByText(/ML-лимиты не загрузились/)).toBeVisible();
    await expect(page.getByText('Лимиты по сегментам')).toHaveCount(0);
    await expect(page.getByText(/ML-рекомендации (включены|отключены) глобально/)).toHaveCount(0);
  } finally {
    await repair();
  }
  await retryLive();
  await expect(page.getByText('Лимиты по сегментам')).toBeVisible();
});

test('A/B-эксперименты: серверный z-тест рендерится', async () => {
  await page.locator('aside >> text=Эксперименты').first().click();
  await expect(page.getByText('LightGBM vs SVD-baseline (ranking)').first()).toBeVisible();
  await expect(page.getByText('p-value')).toBeVisible();
  await expect(page.getByText('Статистически значимо')).toBeVisible();
  await expect(page.getByTestId('ab-verdict')).toContainText('«treatment» лучше контроля «control»');
  // Во сколько обошёлся вариант: всего, на клиента, на принявшего.
  const [control, treatment] = [page.getByTestId('ab-cost').nth(0), page.getByTestId('ab-cost').nth(1)];
  await expect(control.locator('strong')).toHaveText(['8 200,00 ₽', '8,20 ₽', '100,00 ₽']);
  await expect(treatment.locator('strong')).toHaveText(['15 600,00 ₽', '15,60 ₽', '150,00 ₽']);
  await expect(treatment.getByText('покупок с кэшбэком: 78')).toBeVisible();
});

test('A/B: значимо, но тест хуже контроля — «катить не стоит», а не «в прод» (B34)', async () => {
  await page.locator('aside >> text=Эксперименты').first().click();
  await page.getByText('Промо-ранкер v2 vs v1').first().click();
  // Контроль — явная роль из API (is_control), ровно один вариант.
  await expect(page.getByTestId('ab-control')).toHaveCount(1);
  await expect(page.getByTestId('ab-verdict')).toContainText('«ranker-v2» хуже контроля «ranker-v1»');
  await expect(page.getByTestId('ab-verdict')).not.toContainText('катить в прод');
  await expect(page.getByText('-3.50 п.п.')).toBeVisible();
  await expect(page.getByText('Расход неизвестен: показы записаны без предложений')).toHaveCount(2);
});

test('A/B: новый эксперимент выбирает порядок и число предложений, одинаковые варианты не создать', async () => {
  await page.locator('aside >> text=Эксперименты').first().click();
  await page.getByRole('button', { name: /Новый эксперимент/ }).click();
  const field = (label: string) => page.locator('div', { has: page.getByText(label, { exact: true }) }).last();
  await page.getByPlaceholder('Например: высокая ставка первой').fill('Три предложения');
  await field('Порядок предложений B').locator('select').selectOption('LightGBMRanker');
  const create = page.getByRole('button', { name: 'Создать', exact: true });
  await expect(page.getByText(/Варианты одинаковые/)).toBeVisible();
  await expect(create).toBeDisabled();
  await field('Сколько предложений B').locator('input').fill('3');
  const [request] = await Promise.all([
    page.waitForRequest(r => r.method() === 'POST' && new URL(r.url()).pathname.endsWith('/experiments')),
    create.click(),
  ]);
  const { variants } = request.postDataJSON();
  expect(variants.map((v: Record<string, unknown>) => [v.strategy_class, v.strategy_params])).toEqual([
    ['LightGBMRanker', null],
    ['LightGBMRanker', { top_k: 3 }],
  ]);
  await expect(page.getByText('предложений: 3')).toBeVisible();
  await expect(page.getByRole('button', { name: /Запустить/ })).toBeVisible();
});

test('ML-лимиты читаются из API и сохраняются через PUT', async () => {
  await page.locator('aside >> text=ML-лимиты').first().click();
  // значения корзины premium из стаба: max 15% / бюджет 200 000
  await expect(page.getByText('Контроль ML-предложений')).toBeVisible();
  const toggle = page.getByText(/ML-рекомендации включены глобально/);
  await expect(toggle).toBeVisible();
});

// ── B39: kill switch ML-лимитов не «открыт при сбое» ────────────────────────
const ML_LIMITS_PATH = '/api/campaigns/ml-limits';
/** Глобальный kill switch ML — ToggleSwitch слева от подписи. */
const mlKillSwitch = (p: Page) => p.getByText(/ML-рекомендации (включены|отключены) глобально/)
  .locator('xpath=../preceding-sibling::div[1]');
const mlSave = (p: Page) => p.getByRole('button', { name: 'Сохранить', exact: true });
const mlDirty = (p: Page) => p.getByText('Есть несохранённые изменения');
const mlUnpublished = 'Сохранено, но ещё не применено — будет повторено автоматически';

function waitMlLimits(p: Page, method: 'GET' | 'PUT'): Promise<Response> {
  return p.waitForResponse(
    r => new URL(r.url()).pathname === ML_LIMITS_PATH && r.request().method() === method,
  );
}

test('ML-лимиты: «Сохранить» → PUT 200 → «записаны в БД», снапшот R7 обновлён', async () => {
  await mlKillSwitch(page).click();                                  // выключить ML
  await expect(page.getByText('ML-рекомендации отключены глобально')).toBeVisible();
  const put = waitMlLimits(page, 'PUT');
  await mlSave(page).click();
  const resp = await put;
  expect(resp.status()).toBe(200);
  expect(resp.request().postDataJSON().global_enabled).toBe(false);
  await expect(page.getByText(/Лимиты записаны в БД/)).toBeVisible();
  await expect(mlDirty(page)).toHaveCount(0);
  expect((await stubState()).ml_limits_snapshot.global_enabled).toBe(false);
});

test('ML-лимиты: 503 «saved but not published» → «Сохранено, но ещё не применено…», затем переиздано (B39)', async () => {
  await expect(page.getByText(/Лимиты записаны в БД/)).toHaveCount(0);  // прошлый тост ушёл
  await stubControl('config', { ml_limits_publish_down: true });
  let publishes: number;
  try {
    await mlKillSwitch(page).click();                                // включить ML обратно
    const put = waitMlLimits(page, 'PUT');
    const reread = waitMlLimits(page, 'GET');
    await mlSave(page).click();
    expect((await put).status()).toBe(503);
    await expect(page.getByText(mlUnpublished)).toBeVisible();
    await expect(page.getByText(/ошибка сервера \(503\)/)).toHaveCount(0);
    // Изменение уже в БД: форма не «грязная», лимиты перечитаны из API.
    await expect(mlDirty(page)).toHaveCount(0);
    expect((await (await reread).json()).global_enabled).toBe(true);
    await expect(page.getByText('ML-рекомендации включены глобально')).toBeVisible();
    // Serving-путь (R7) пока видит прежний снапшот.
    const st = await stubState();
    expect(st.ml_limits_snapshot.global_enabled).toBe(false);
    publishes = st.ml_limits_publishes;
  } finally {
    await stubControl('config', { ml_limits_publish_down: false });
  }
  // Снапшот доставляет фоновая задача republish — без повторного PUT.
  const puts = apiCalls.filter(c => c === `PUT ${ML_LIMITS_PATH}`).length;
  await expect.poll(async () => (await stubState()).ml_limits_snapshot.global_enabled,
    { timeout: 10_000 }).toBe(true);
  expect((await stubState()).ml_limits_publishes).toBe(publishes + 1);
  expect(apiCalls.filter(c => c === `PUT ${ML_LIMITS_PATH}`)).toHaveLength(puts);
});

test('ML-лимиты: прочий 503 (шлюз) — ошибка, изменения не сохранены', async () => {
  await expect(page.getByText(mlUnpublished)).toHaveCount(0);
  const putUrl = (u: URL) => u.pathname === ML_LIMITS_PATH;
  await page.route(putUrl, route => (route.request().method() === 'PUT'
    ? route.fulfill({
        status: 503, contentType: 'application/json',
        body: JSON.stringify({ detail: 'Service Unavailable' }),
      })
    : route.fallback()));
  try {
    await mlKillSwitch(page).click();
    await mlSave(page).click();
    await expect(page.getByText('Campaign Manager: ошибка сервера (503)')).toBeVisible();
    await expect(page.getByText(mlUnpublished)).toHaveCount(0);
    await expect(mlDirty(page)).toBeVisible();                        // повторить можно
  } finally {
    await page.unroute(putUrl);
  }
  await page.getByRole('button', { name: 'Отменить', exact: true }).click();
  await expect(page.getByText('ML-рекомендации включены глобально')).toBeVisible();
});

test('ростер пользователей из /auth/users', async () => {
  await page.locator('aside >> text=Пользователи').first().click();
  await expect(page.getByText('m.sokolova@bank.ru')).toBeVisible();
  await expect(page.getByText('d.ivanov@bank.ru')).toBeVisible();
  // ADMIN может назначить роль ADMIN (этап B: не-ADMIN — нет).
  const analystRow = page.locator('tr', { hasText: 'd.ivanov@bank.ru' });
  await expect(analystRow.locator('select option', { hasText: 'Администратор' })).toHaveCount(1);
  // B51: email — логин, сервер его не меняет: в форме правки он только для чтения
  // (раньше правка «успешна», а email молча оставался прежним).
  await analystRow.getByTitle('Редактировать').click();
  const email = page.locator('input[type=email]');
  await expect(email).toHaveValue('d.ivanov@bank.ru');
  await expect(email).toHaveAttribute('readonly', '');
  await expect(page.getByText('Email — это логин, он не меняется.', { exact: false })).toBeVisible();
  await page.getByRole('button', { name: 'Отмена', exact: true }).click();
});

test('матрица прав редактируется через /roles/:role/permissions (фаза 26)', async () => {
  await page.getByText('Матрица прав').click();
  await expect(page.getByText(/Изменения матрицы прав применяются немедленно/)).toBeVisible();
  // Тоггл ячейки «Кампании — создание» у аналитика (3-я роль-колонка) → PATCH.
  const row = page.locator('tr', { hasText: 'Кампании — создание' });
  await row.locator('td').nth(3).locator('div').first().click();
  await expect(page.getByText('Права роли обновлены')).toBeVisible();
});

test('справочники сегментов и MCC загружены из reference API (фаза 21)', async () => {
  // useReference вызывается в live-режиме сразу после логина; данные визарда
  // и фильтров идут из API, а не из mockData.
  await expect
    .poll(() => refHits.some(r => r.url.includes('/reference/segments') && r.status === 200),
      { timeout: 8000 })
    .toBe(true);
  await expect
    .poll(() => refHits.some(r => r.url.includes('/reference/mcc-categories') && r.status === 200))
    .toBe(true);
});

test('визард кампании берёт MCC-категории из справочника', async () => {
  await page.locator('aside >> text=Кампании').first().click();
  await page.getByRole('button', { name: /Новая кампания/ }).click();
  await expect(page.getByText(/Шаг 1 из 5/)).toBeVisible();
  // Шаг 1 → 3 (категории): имя+даты+ставка валидны, затем сегмент.
  await page.getByPlaceholder(/Летний кэшбэк/).fill('E2E справочник');
  await page.locator('input[type="date"]').first().fill('2026-06-01');
  await page.locator('input[type="date"]').nth(1).fill('2026-06-30');
  await page.getByRole('button', { name: /Далее/ }).click();     // → аудитория
  await page.getByText('Премиум').first().click();               // сегмент из справочника
  await page.getByRole('button', { name: /Далее/ }).click();     // → категории
  await expect(page.getByText('Книги')).toBeVisible();       // MCC 5942 из reference API
  await expect(page.getByText('MCC 5942')).toBeVisible();

  // Сразу — 12 ходовых; остальные находит поиск, выбранная остаётся на виду.
  const tiles = page.getByText(/^MCC \d{4}$/);
  await expect(tiles).toHaveCount(12);
  await expect(page.getByText('Стоматология')).toBeHidden();
  const search = page.getByPlaceholder(/Поиск по названию/);
  await search.fill('стомат');
  await expect(tiles).toHaveText(['MCC 8021']);
  await page.getByText('MCC 8021').click();
  await search.fill('нет такой');
  await expect(page.getByText('Ничего не найдено')).toBeVisible();
  await search.fill('');
  await expect(tiles).toHaveCount(13);
  await expect(page.getByText('MCC 8021')).toBeVisible();
  await page.getByRole('button', { name: 'Показать все категории (47)' }).click();
  await expect(tiles).toHaveCount(47);
  await expect(page.getByRole('button', { name: /Показать все категории/ })).toBeHidden();
  // закрываем визард, чтобы модалка не перехватывала клики следующих тестов
  await page.locator('button:has-text("×")').first().click();
  await expect(page.getByText(/Шаг \d из 5/)).toBeHidden();
});

test('визард: охват считает сервер, с учётом RFM, согласий и отказов', async () => {
  const reach = page.getByTestId('reach');
  await page.locator('aside >> text=Кампании').first().click();
  await page.getByRole('button', { name: /Новая кампания/ }).click();
  await page.getByPlaceholder(/Летний кэшбэк/).fill('E2E охват');
  await page.locator('input[type="date"]').first().fill('2026-06-01');
  await page.locator('input[type="date"]').nth(1).fill('2026-06-30');
  await page.getByRole('button', { name: /Далее/ }).click();
  await expect(reach).toHaveText('0');

  // Нетронутые ползунки — «без фильтра»: rfm_min и rfm_max не уходят.
  // Контрольная группа 10% включена сразу и из охвата вычтена.
  const estimate = (r: Response) => r.url().includes('/audience/estimate');
  const first = page.waitForResponse(estimate);
  await page.getByText('Бизнес', { exact: true }).click();        // 87 000 клиентов
  expect(new URL((await first).url()).search).toBe('?segment_ids=1&control_share=0.1');
  await expect(reach).toHaveText('70К');
  await expect(page.getByText(/из 87\s000 в выбранных сегментах/)).toBeVisible();
  await expect(page.getByText(/Не получат: нет согласия — 8\s?700, контрольная группа — 7\s?830$/)).toBeVisible();
  await page.getByLabel(/Контрольная группа/).fill('0');
  await expect(reach).toHaveText('78К');
  await expect(page.getByText(/узнать, сколько покупок добавил кэшбэк, будет нельзя/)).toBeVisible();
  await expect(page.getByText(/без фильтра: участвуют и новые клиенты/)).toBeVisible();

  // Фильтр сужает охват.
  await page.locator('input[type="range"]').first().fill('4');
  await expect(reach).toHaveText('61К');
  await expect(page.getByText(/вне RFM-фильтра — 17\s400/)).toBeVisible();

  // Сервер не ответил — ошибка с повтором, а не размер сегментов.
  await page.route('**/audience/estimate?*', r => r.fulfill({ status: 500, json: { detail: 'boom' } }));
  await page.locator('input[type="range"]').first().fill('3');
  await expect(page.getByText(/Не удалось посчитать охват/)).toBeVisible({ timeout: 10_000 });
  await expect(reach).toHaveText('—');
  await page.unroute('**/audience/estimate?*');
  await page.getByRole('button', { name: 'Повторить' }).click();
  await expect(reach).toHaveText('61К');

  // На ревью учтены и отказы от выбранной категории.
  await page.getByRole('button', { name: /Далее/ }).click();
  await page.getByText('Аптеки', { exact: true }).click();
  await page.getByRole('button', { name: /Далее/ }).click();
  await page.getByRole('button', { name: /Далее/ }).click();
  await expect(page.getByText('60К клиентов')).toBeVisible();
  await page.locator('button:has-text("×")').first().click();
  await expect(page.getByText(/Шаг \d из 5/)).toBeHidden();
});

test('визард сохраняет дневной лимит; он виден при повторном открытии (фаза 22)', async () => {
  await page.locator('aside >> text=Кампании').first().click();
  await page.getByRole('button', { name: /Новая кампания/ }).click();
  // Шаг 1: основные (имя без слов «дневной/лимит», чтобы не ловить label)
  await page.getByPlaceholder(/Летний кэшбэк/).fill('Кампания-ф22');
  await page.locator('input[type="date"]').first().fill('2026-07-01');
  await page.locator('input[type="date"]').nth(1).fill('2026-07-31');
  await page.getByRole('button', { name: /Далее/ }).click();
  // Шаг 2: аудитория
  await page.getByText('Премиум').first().click();
  await page.getByLabel(/Контрольная группа/).fill('20');
  await page.getByRole('button', { name: /Далее/ }).click();
  // Шаг 3: категория
  await page.getByText('Книги').first().click();
  await page.getByRole('button', { name: /Далее/ }).click();
  // Шаг 4: бюджет — задаём отличимый дневной лимит 80 000 (2-й number-инпут)
  await page.locator('input[type="number"]').nth(1).fill('80000');
  await page.getByLabel('За одну покупку').fill('1500');
  await page.getByLabel('На клиента в месяц').fill('4000');
  await page.getByRole('button', { name: /Далее/ }).click();
  // Шаг 5: сохраняем черновик (POST /campaigns с полями визарда)
  await expect(page.getByText('20% без предложений')).toBeVisible();
  const created = waitForCreate(page);
  await page.getByRole('button', { name: /Сохранить черновик/ }).click();
  expect((await created).request().postDataJSON()).toMatchObject({
    control_share: '0.2', max_cashback_per_purchase: '1500', max_cashback_per_month: '4000',
  });
  await expect(page.getByText(/Кампания создана/)).toBeVisible();
  // Открываем созданную кампанию — дневной лимит вернулся из API (не 0).
  await page.getByText('Кампания-ф22').first().click();
  await expect(page.getByText('Дневной лимит', { exact: true })).toBeVisible();
  await expect(page.getByText('₽80К')).toBeVisible();
  await expect(page.getByText('20% клиентов')).toBeVisible();
  await expect(page.getByText(/^₽1\s500 за покупку, ₽4\s000 на клиента в месяц$/)).toBeVisible();
});

// ── B46: мастер сохраняет и отправляет на запуск; запускает другой сотрудник ─
const CAMPAIGNS_PATH = '/api/campaigns/campaigns';

/** Записывает мутации кампаний (всё, кроме GET) как «METHOD path?query». */
function recordCampaignMutations(p: Page): { calls: string[]; stop: () => void } {
  const calls: string[] = [];
  const onRequest = (r: Request) => {
    const u = new URL(r.url());
    if (u.pathname.startsWith(CAMPAIGNS_PATH) && r.method() !== 'GET') {
      calls.push(`${r.method()} ${u.pathname}${u.search}`);
    }
  };
  p.on('request', onRequest);
  return { calls, stop: () => p.off('request', onRequest) };
}

function waitForCreate(p: Page): Promise<Response> {
  return p.waitForResponse(
    r => new URL(r.url()).pathname === CAMPAIGNS_PATH && r.request().method() === 'POST',
  );
}

/**
 * Ждёт, пока уйдёт тост прошлого действия с кампанией (живёт 3 с): иначе
 * его текст засчитался бы следующему действию.
 */
async function waitSaveToastGone(p: Page): Promise<void> {
  await expect(p.getByText(
    /Кампания (создана|обновлена|сохранена|отправлена|активирована|запущена|возвращена|удалена)|Изменения сохранены/,
  )).toHaveCount(0);
}

const wizardOpen = (p: Page) => p.getByText(/Шаг \d из 5/);
const sendBtn = (p: Page) => p.getByRole('button', { name: 'Отправить на запуск' });
const launchBtn = (p: Page) => p.getByRole('button', { name: 'Запустить', exact: true });
const launchNote = (p: Page) => p.getByTestId('campaign-launch');

/** Второй сотрудник работает в своём браузере — здесь прямо через API. */
type StubCampaign = {
  campaign_id: string; budget_total: string;
  launch: { return_reason: string | null };
  changes: Array<{ change_id: string }>;
};
async function asMarketer() {
  const json = { 'Content-Type': 'application/json' };
  const login = await (await stubApi('/auth/login', {
    method: 'POST', headers: json, body: JSON.stringify(STUB_USERS.marketer),
  })).json();
  return async (method: string, path: string, body?: unknown): Promise<StubCampaign> => {
    const r = await stubApi(path, {
      method, headers: { ...json, Authorization: `Bearer ${login.access_token}` },
      body: body === undefined ? undefined : JSON.stringify(body),
    });
    expect(r.ok, `${method} ${path}: ${r.status}`).toBe(true);
    return r.json();
  };
}

/** Черновик маркетолога, уже отправленный на запуск; список на странице свежий. */
async function submittedByMarketer(name: string, startInDays = 0) {
  const api = await asMarketer();
  const { campaign_id: id } = await api('POST', '/campaigns', {
    name, target_segment_ids: [9, 10], mcc_codes: ['5942'], cashback_rate: '5',
    budget_total: '100000', allowed_channels: ['ONLINE'],
    start_date: `${isoDay(startInDays)}T00:00:00Z`, end_date: `${isoDay(startInDays + 30)}T00:00:00Z`,
  });
  await api('POST', `/campaigns/${id}/submit`);
  await openCampaign(name);
  return { id, api };
}

/** Карточка кампании из свежего списка: правки шли мимо этой страницы. */
async function openCampaign(name: string) {
  await page.reload();
  await page.locator('aside >> text=Кампании').first().click();
  await page.getByText(name).first().click();
}

test('«Отправить на запуск»: POST /campaigns → POST …/submit, кампания ждёт другого сотрудника (B46)', async () => {
  await waitSaveToastGone(page);
  await openNewCampaignWizard(page);
  await fillWizardToReview(page, 'Запуск-B46');
  await expect(page.getByText(/Запуск подтверждает другой сотрудник/)).toBeVisible();
  const rec = recordCampaignMutations(page);
  const createdResp = waitForCreate(page);
  try {
    await sendBtn(page).click();
    const created = await (await createdResp).json();
    // Отправляется именно созданная кампания и строго после создания.
    await expect.poll(() => rec.calls).toEqual([
      `POST ${CAMPAIGNS_PATH}`,
      `POST ${CAMPAIGNS_PATH}/${created.campaign_id}/submit`,
    ]);
  } finally {
    rec.stop();
  }
  await expect(page.getByText('Кампания создана и отправлена на запуск')).toBeVisible();
  // Список перечитан из стаба: кампания ждёт запуска, а не работает.
  await page.getByText(/^Активные \(/).click();
  await expect(page.getByText('Запуск-B46')).toHaveCount(0);
  await page.getByText(/^Черновики \(/).click();
  await expect(page.getByText('Запуск-B46')).toHaveCount(0);
  await page.getByText(/^Ждут решения \(/).click();
  await page.getByText('Запуск-B46').first().click();
  // Свою кампанию не запускает даже администратор.
  await expect(launchNote(page)).toContainText('Подтвердить запуск должен другой сотрудник');
  await expect(launchBtn(page)).toHaveCount(0);
  await expect(page.getByRole('button', { name: 'Вернуть', exact: true })).toHaveCount(0);
  await page.getByText(/^Все \(/).click();
});

test('чужой черновик: видно, кто отправил; «Запустить» → POST …/approve, кампания активна', async () => {
  await waitSaveToastGone(page);
  await page.getByText('Электроника 4% (ждёт запуска)').first().click();
  await expect(launchNote(page)).toContainText('Мария Соколова');
  const approved = page.waitForRequest(r => /\/approve$/.test(r.url()));
  await launchBtn(page).click();
  // Запускают ту отправку, которую видели.
  expect((await approved).postDataJSON().submitted_at).toBeTruthy();
  await expect(page.getByText('Кампания запущена')).toBeVisible();
  await expect(launchNote(page)).toHaveCount(0);
  await expect(page.getByText(/^Аристарх Панин, \d\d\.\d\d\.\d{4}/)).toBeVisible();
  await page.getByText(/^Активные \(/).click();
  await expect(page.getByText('Электроника 4% (ждёт запуска)').first()).toBeVisible();
  await page.getByText(/^Все \(/).click();
});

test('черновик изменили, пока его смотрели → 409, на экране новый; «Вернуть» — с причиной', async () => {
  await waitSaveToastGone(page);
  const { id, api } = await submittedByMarketer('Книги-на-проверку');
  await expect(page.getByText('₽100К')).toBeVisible();
  await api('PATCH', `/campaigns/${id}`, { budget_total: '900000' });
  await api('POST', `/campaigns/${id}/submit`);
  await launchBtn(page).click();
  await expect(page.getByText(/campaign changed after you opened it/)).toBeVisible();
  await expect(page.getByText('₽900К')).toBeVisible();     // карточка — уже новая версия
  await expect(page.getByText('Кампания запущена')).toHaveCount(0);

  await page.getByRole('button', { name: 'Вернуть', exact: true }).click();
  const sendBack = page.getByRole('button', { name: 'Вернуть на доработку' });
  await expect(sendBack).toBeDisabled();
  await page.getByLabel('Что исправить').fill('Бюджет больше согласованного');
  await sendBack.click();
  await expect(page.getByText('Кампания возвращена на доработку')).toBeVisible();
  await expect(launchNote(page)).toHaveText('Вернули на доработку: Бюджет больше согласованного');
  expect((await api('GET', `/campaigns/${id}`)).launch.return_reason).toBe('Бюджет больше согласованного');
});

test('запущенной кампании добавляют денег и дней: просит один, подтверждает другой', async () => {
  await waitSaveToastGone(page);
  const { id, api } = await submittedByMarketer('Книги-пополнение');
  await launchBtn(page).click();
  await expect(page.getByText('Кампания запущена')).toBeVisible();
  const note = page.getByTestId('campaign-change');
  const form = page.getByTestId('campaign-change-form');
  const send = form.getByRole('button', { name: 'На подтверждение' });
  const approve = page.getByRole('button', { name: 'Подтвердить', exact: true });
  await expect(page.getByRole('button', { name: 'Редактировать', exact: true })).toHaveCount(0);

  await page.getByRole('button', { name: 'Бюджет и срок' }).click();
  await expect(send).toBeDisabled();                       // ничего не изменили
  await form.locator('input[type="number"]').fill('90000');
  await expect(form).toContainText('Бюджет можно только увеличить');
  await expect(send).toBeDisabled();
  await form.locator('input[type="number"]').fill('250000');
  await form.locator('input[type="date"]').fill(isoDay(-1));
  await expect(form).toContainText('Срок можно только продлить');
  await form.locator('input[type="date"]').fill(isoDay(45));
  const asked = page.waitForRequest(r => r.method() === 'POST' && r.url().endsWith(`/${id}/changes`));
  await send.click();
  expect((await asked).postDataJSON()).toEqual({
    budget_total: '250000', end_date: `${isoDay(45)}T23:59:59Z`,
  });
  await expect(page.getByText('Изменение отправлено на подтверждение')).toBeVisible();
  await expect(note).toContainText(/бюджет ₽100\s000 → ₽250\s000, окончание/);
  // Свой запрос не подтверждает даже администратор; кампания пока прежняя.
  await expect(note).toContainText('Подтвердить должен другой сотрудник');
  await expect(approve).toHaveCount(0);
  await expect(page.getByText('₽100К')).toBeVisible();
  for (const tab of [/^Ждут решения \(/, /^Активные \(/]) {
    await page.getByText(tab).click();
    await expect(page.getByText('Книги-пополнение').first()).toBeVisible();
  }

  const [first] = (await api('GET', `/campaigns/${id}`)).changes;
  await api('POST', `/campaigns/${id}/changes/${first.change_id}/approve`);
  await api('POST', `/campaigns/${id}/changes`, { budget_total: '400000' });
  await openCampaign('Книги-пополнение');
  await expect(page.getByText('₽250К')).toBeVisible();
  await expect(page.getByText(/^Изменено /)).toHaveCount(1);

  // Запрос маркетолога: отказ — с причиной, следующий — подтверждён.
  await expect(note).toContainText('Мария Соколова');
  await page.getByRole('button', { name: 'Отклонить', exact: true }).click();
  await page.getByLabel('Почему отклоняете').fill('Денег нет до конца месяца.');
  await page.getByRole('button', { name: 'Отклонить изменение' }).click();
  await expect(note).toContainText('Изменение отклонено: Денег нет до конца месяца.');
  expect((await api('GET', `/campaigns/${id}`)).budget_total).toBe('250000');
  await api('POST', `/campaigns/${id}/changes`, { budget_total: '300000' });
  await openCampaign('Книги-пополнение');
  await approve.click();
  await expect(page.getByText('Изменение подтверждено и уже действует')).toBeVisible();
  await expect(page.getByText('₽300К')).toBeVisible();
  await expect(note).toHaveCount(0);
  await expect(page.getByText(/^Изменено /)).toHaveCount(2);
});

test('свой запрос на пополнение можно отозвать', async () => {
  await page.getByRole('button', { name: 'Бюджет и срок' }).click();
  const form = page.getByTestId('campaign-change-form');
  await form.locator('input[type="number"]').fill('350000');
  await form.getByRole('button', { name: 'На подтверждение' }).click();
  await page.getByRole('button', { name: 'Отозвать запрос' }).click();
  await expect(page.getByText('Запрос отозван')).toBeVisible();
  await expect(page.getByTestId('campaign-change')).toHaveCount(0);
  await expect(page.getByText('₽300К')).toBeVisible();
  await expect(page.getByRole('button', { name: 'Бюджет и срок' })).toBeVisible();
});

test('двойной клик по «Отправить на запуск» → одна кампания и одна отправка (B46)', async () => {
  // Медленная сеть: ответ на создание задерживаем, чтобы второй клик
  // гарантированно пришёлся на ещё открытый визард.
  const slowCreate = (u: URL) => u.pathname === CAMPAIGNS_PATH;
  await page.route(slowCreate, async route => {
    if (route.request().method() === 'POST') await new Promise(r => setTimeout(r, 600));
    await route.fallback();
  });
  await waitSaveToastGone(page);
  await openNewCampaignWizard(page);
  await fillWizardToReview(page, 'Дабл-клик-B46');
  const rec = recordCampaignMutations(page);
  try {
    await sendBtn(page).dblclick();
    // Визард закрывается не раньше ответа на (задержанный) первый POST, а
    // второй клик обработан сразу — второй POST, если бы был, уже записан.
    await expect(wizardOpen(page)).toBeHidden();
    expect(rec.calls.filter(c => c === `POST ${CAMPAIGNS_PATH}`)).toHaveLength(1);
    expect(rec.calls.filter(c => c.endsWith('/submit'))).toHaveLength(1);
    await expect(page.getByText('Кампания создана и отправлена на запуск')).toBeVisible();
  } finally {
    rec.stop();
    await page.unroute(slowCreate);
  }
  await expect(page.getByText('Дабл-клик-B46')).toHaveCount(1);
});

test('отправка отклонена после создания → «сохранена как черновик», без ложного успеха (B46)', async () => {
  const submitUrl = (u: URL) => /^\/api\/campaigns\/campaigns\/[0-9a-f-]{36}\/submit$/.test(u.pathname);
  await page.route(submitUrl, route => route.fulfill({
    status: 409,
    contentType: 'application/json',
    body: JSON.stringify({ detail: 'submission rejected (e2e)' }),
  }));
  await waitSaveToastGone(page);
  await openNewCampaignWizard(page);
  await fillWizardToReview(page, 'Сбой-запуска-B46');
  const rec = recordCampaignMutations(page);
  const createdResp = waitForCreate(page);
  try {
    await sendBtn(page).click();
    const created = await (await createdResp).json();
    await expect.poll(() => rec.calls).toEqual([
      `POST ${CAMPAIGNS_PATH}`,
      `POST ${CAMPAIGNS_PATH}/${created.campaign_id}/submit`,
    ]);
    await expect(page.getByText(/Кампания сохранена как черновик/)).toBeVisible();
    await expect(page.getByText(/Кампания создана/)).toHaveCount(0);
    // Визард закрыт: повторная отправка создала бы дубль.
    await expect(wizardOpen(page)).toBeHidden();
  } finally {
    rec.stop();
    await page.unroute(submitUrl);
  }
  await page.getByText(/^Черновики \(/).click();
  await expect(page.getByText('Сбой-запуска-B46')).toBeVisible();
});

test('«Сохранить черновик» → только POST, без отправки; кампания в черновиках (B46)', async () => {
  await waitSaveToastGone(page);
  await openNewCampaignWizard(page);
  await fillWizardToReview(page, 'Черновик-B46');
  const rec = recordCampaignMutations(page);
  try {
    await page.getByRole('button', { name: /Сохранить черновик/ }).click();
    await expect(wizardOpen(page)).toBeHidden();
    expect(rec.calls).toEqual([`POST ${CAMPAIGNS_PATH}`]);
    await expect(page.getByText('Кампания создана и добавлена в список')).toBeVisible();
  } finally {
    rec.stop();
  }
  await page.getByText(/^Черновики \(/).click();
  await expect(page.getByText('Черновик-B46')).toBeVisible();
});

test('черновик → «Редактировать» → «Отправить на запуск»: PATCH полей, затем POST …/submit (B46)', async () => {
  await waitSaveToastGone(page);
  await page.locator('aside >> text=Дашборд').first().click();
  await page.locator('aside >> text=Кампании').first().click();
  await page.getByText('Черновик-B46').first().click();
  await page.getByRole('button', { name: 'Редактировать', exact: true }).click();
  await expect(page.getByText(/Шаг 1 из 5/)).toBeVisible();
  for (let i = 0; i < 4; i++) await page.getByRole('button', { name: /Далее/ }).click();
  await expect(page.getByText(/Шаг 5 из 5/)).toBeVisible();
  const rec = recordCampaignMutations(page);
  try {
    await sendBtn(page).click();
    await expect(wizardOpen(page)).toBeHidden();
    const id = /^PATCH \/api\/campaigns\/campaigns\/([0-9a-f-]{36})$/.exec(rec.calls[0] ?? '')?.[1];
    expect(id, `первый вызов: ${rec.calls[0]}`).toBeTruthy();
    // Сначала правка полей черновика, затем отправка именно этой кампании.
    expect(rec.calls).toEqual([
      `PATCH ${CAMPAIGNS_PATH}/${id}`,
      `POST ${CAMPAIGNS_PATH}/${id}/submit`,
    ]);
    await expect(page.getByText('Кампания обновлена и отправлена на запуск')).toBeVisible();
  } finally {
    rec.stop();
  }
  await page.getByText(/^Ждут решения \(/).click();
  await expect(page.getByText('Черновик-B46').first()).toBeVisible();
  await page.getByText(/^Все \(/).click(); // следующие тесты ждут нефильтрованный список
});

// ── Этап C: архив вместо удаления (B24), окно дат при запуске (B25) ─────────
const ARCHIVED = 'Кинотеатры 8% (архив)';   // архивная кампания стаба
const deleteBtn = (p: Page) => p.getByRole('button', { name: 'Удалить кампанию' });
const archiveBtn = (p: Page) => p.getByRole('button', { name: 'В архив', exact: true });
const archiveToggle = (p: Page) => p.getByLabel('Показать архив');

test('архивные кампании скрыты; «Показать архив» → GET /campaigns?include_archived=true (B24)', async () => {
  await page.locator('aside >> text=Дашборд').first().click();
  await page.locator('aside >> text=Кампании').first().click();
  await expect(page.getByText('Супермаркеты 5% (live)').first()).toBeVisible();
  await expect(page.getByText(ARCHIVED)).toHaveCount(0);
  // До тумблера список ни разу не запрашивал архив.
  expect(listQueries.length).toBeGreaterThan(0);
  expect(listQueries.filter(q => q.includes('include_archived'))).toEqual([]);

  const archivedList = page.waitForRequest(r => {
    const u = new URL(r.url());
    return u.pathname === CAMPAIGNS_PATH && u.searchParams.get('include_archived') === 'true';
  });
  await archiveToggle(page).check();
  await archivedList;
  await page.getByText(ARCHIVED).first().click();
  await expect(page.getByText('В архиве с')).toBeVisible();
  await expect(page.getByText('В архиве', { exact: true })).toHaveCount(2);  // карточка + панель
  await expect(page.getByRole('button', { name: 'Редактировать', exact: true })).toHaveCount(0);
  await expect(page.locator('header').getByText('LIVE API')).toBeVisible();  // без мигания в демо
  await archiveToggle(page).uncheck();
  await expect(page.getByText(ARCHIVED)).toHaveCount(0);
});

test('с историей — «В архив» вместо «Удалить» → POST …/archive; активная — ни то ни другое (B24)', async () => {
  await waitSaveToastGone(page);
  await page.getByText('Электроника 4% (ждёт запуска)').first().click();   // уже ACTIVE
  await expect(deleteBtn(page)).toHaveCount(0);
  await expect(archiveBtn(page)).toHaveCount(0);
  await expect(page.getByText('Отправить в архив можно после паузы или завершения')).toBeVisible();

  await page.getByText('Кафе черновик с историей (live)').first().click();  // DRAFT, есть история
  await expect(deleteBtn(page)).toHaveCount(0);
  await expect(archiveBtn(page)).toHaveCount(0);
  await expect(page.getByText('У черновика уже есть история — удалить его нельзя')).toBeVisible();

  await page.getByText('Аптеки 6% (live)').first().click();           // PAUSED, есть история
  await expect(deleteBtn(page)).toHaveCount(0);
  const rec = recordCampaignMutations(page);
  try {
    await archiveBtn(page).click();
    await page.getByRole('button', { name: 'Подтвердить архивацию' }).click();
    await expect(page.getByText('Кампания отправлена в архив')).toBeVisible();
    expect(rec.calls).toHaveLength(1);
    expect(rec.calls[0]).toMatch(/^POST \/api\/campaigns\/campaigns\/[0-9a-f-]{36}\/archive$/);
  } finally {
    rec.stop();
  }
  await expect(page.getByText('Аптеки 6% (live)')).toHaveCount(0);
  await archiveToggle(page).check();
  await expect(page.getByText('Аптеки 6% (live)').first()).toBeVisible();
  await archiveToggle(page).uncheck();
});

test('запуск с будущим стартом: starts_in_future → «запустится ДД.ММ.ГГГГ» (B25)', async () => {
  await waitSaveToastGone(page);
  await submittedByMarketer('Будущий-старт-B25', 7);
  const approved = page.waitForResponse(r => /\/approve$/.test(r.url()));
  await launchBtn(page).click();
  expect((await (await approved).json()).starts_in_future).toBe(true);
  await expect(page.getByText(`Кампания активирована — запустится ${ruDay(isoDay(7))}`)).toBeVisible();
  await expect(page.getByText('Кампания запущена')).toHaveCount(0);
});

test('запуск после end_date → 409, кампания остаётся черновиком (B25)', async () => {
  await waitSaveToastGone(page);
  await openNewCampaignWizard(page);
  await fillWizardToReview(page, 'Закончилась-B25', { startInDays: -40, days: 10 });
  await page.getByRole('button', { name: /Сохранить черновик/ }).click();
  await expect(wizardOpen(page)).toBeHidden();
  await waitSaveToastGone(page);
  await page.getByText('Закончилась-B25').first().click();
  const submitted = page.waitForResponse(r => /\/submit$/.test(r.url()));
  await page.getByRole('button', { name: 'На запуск', exact: true }).click();
  expect((await submitted).status()).toBe(409);
  await expect(page.getByText('campaign has already ended (end_date has passed)')).toBeVisible();
  await expect(page.getByText(/Кампания отправлена/)).toHaveCount(0);
  await page.getByText(/^Черновики \(/).click();
  await expect(page.getByText('Закончилась-B25').first()).toBeVisible();
  await page.getByText(/^Все \(/).click();
});

test('admin удаляет черновик без истории через DELETE /campaigns/:id (фаза 23, B24)', async () => {
  await page.locator('aside >> text=Кампании').first().click();
  await page.getByText('АЗС черновик (live)').first().click();
  await expect(archiveBtn(page)).toHaveCount(0);
  await page.getByRole('button', { name: /Удалить кампанию/ }).click();
  await page.getByRole('button', { name: /Подтвердить удаление/ }).click();
  await expect(page.getByText(/Кампания удалена/)).toBeVisible();
  // список инвалидируется — карточка исчезает из ленты и detail-панели.
  await expect(page.getByText('АЗС черновик (live)')).toHaveCount(0);
});

test('стаб повторяет §3: DELETE кампании с историей → 409, журнал цел; budget/check нет', async () => {
  const login = await stubApi('/auth/login', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(STUB_USERS.admin),
  });
  const auth = { Authorization: `Bearer ${(await login.json()).access_token}` };
  const list = await (await stubApi('/campaigns?include_archived=true', { headers: auth })).json();
  const paused = list.find((c: { name: string }) => c.name === 'Супермаркеты 5% (live)');
  const budget = () => stubApi(`/campaigns/${paused.campaign_id}/budget`, { headers: auth });
  const before = await (await budget()).json();

  const del = await stubApi(`/campaigns/${paused.campaign_id}`, { method: 'DELETE', headers: auth });
  expect(del.status).toBe(409);
  expect((await del.json()).detail).toBe('campaign has history — archive it instead');
  const reserve = await stubApi(`/campaigns/${paused.campaign_id}/budget/check`, {
    method: 'POST', headers: { ...auth, 'Content-Type': 'application/json' },
    body: JSON.stringify({ amount: '100' }),
  });
  expect(reserve.status).toBe(404);
  expect(await (await budget()).json()).toEqual(before);  // ни удаления, ни «резерва»
  expect(Number(before.remaining)).toBe(Number(before.budget_total) - Number(before.budget_spent));

  // Черновик тоже не удаляется, если у него есть история.
  const draft = list.find((c: { name: string }) => c.name === 'Кафе черновик с историей (live)');
  const delDraft = await stubApi(`/campaigns/${draft.campaign_id}`, { method: 'DELETE', headers: auth });
  expect(delDraft.status).toBe(409);
  expect((await delDraft.json()).detail).toBe('campaign has history — archive it instead');
});

test('KPI дашборда берутся из /analytics/kpis (единый источник, фаза 24)', async () => {
  // Дашборд грузится сразу после логина и тянет /kpis (reach 1 245 000 → «1.2М»).
  await expect
    .poll(() => kpiHits.some(r => r.status === 200), { timeout: 8000 })
    .toBe(true);
  await page.locator('aside >> text=Дашборд').first().click();
  await expect(page.getByText('1.2М').first()).toBeVisible();
  // Сводка — активные и на паузе: плитка считает те же кампании, что и суммы.
  await expect(page.getByText(/активные и на паузе, из \d+ всего/)).toBeVisible();
});

test('аналитика: выбор сегмента сужает цифры на сервере (фаза 24)', async () => {
  await page.locator('aside >> text=Аналитика').first().click();
  await expect(page.getByText('Целевая аудитория').first()).toBeVisible();
  // Все сегменты: аудитория воронки стаба 16 200 → «16К».
  await expect(page.getByText('16К').first()).toBeVisible();
  // Выбор сегмента → сервер сужает воронку (×0.2 → 3 240 → «3К»).
  await page.locator('select').nth(1).selectOption('premium');
  await expect(page.getByText('Фильтры активны')).toBeVisible();
  await expect(page.getByText('3К').first()).toBeVisible();
});

// ── B10 / B50: ошибка ≠ «нет данных», в live — никаких мок-данных ───────────
/** Стаб отвечает 500 / «пусто» на перечисленных эндпоинтах аналитики. */
async function analyticsStub(cfg: { fail?: string[]; empty?: string[] }) {
  await stubControl('config', { analytics_fail: cfg.fail ?? [], analytics_empty: cfg.empty ?? [] });
}
const NAN = /\bNaN\b/;
/** Страница заново (фильтры по умолчанию): уход на другую и возврат. */
async function openFresh(label: 'Аналитика' | 'Дашборд') {
  await page.locator(`aside >> text=${label === 'Аналитика' ? 'Дашборд' : 'Кампании'}`).first().click();
  await page.locator(`aside >> text=${label}`).first().click();
}

test('аналитика: 500 /channels → ошибка с «Повторить», а не демо-каналы (B10)', async () => {
  await analyticsStub({ fail: ['channels'] });
  try {
    await openFresh('Аналитика');
    await page.getByRole('button', { name: '7 дн.' }).click();   // новый ключ запроса
    await page.getByText('Эффективность каналов').click();
    await expect(page.getByTestId('live-error').first()).toBeVisible();
    await expect(page.getByText('модельные')).toHaveCount(0);
    await expect(page.getByText('Отправлено / Открыто / Конверсия')).toHaveCount(0);
  } finally {
    await analyticsStub({});
  }
  // Сервер ожил → «Повторить» загружает настоящие каналы.
  await page.getByTestId('live-error').first().getByRole('button', { name: 'Повторить' }).click();
  await expect(page.getByText('Данные каналов — из /analytics/channels (live API)')).toBeVisible();
  await expect(page.getByTestId('live-error')).toHaveCount(0);
  await expect(page.locator('main')).not.toContainText(NAN);
});

test('аналитика: кампания без каналов — «нет данных», а не NaN из демо-генератора (B50)', async () => {
  // Раньше пустой ответ подменялся buildChannels(seededRng(uuid * 13)) → NaN
  // во всех карточках каналов выбранной кампании.
  await analyticsStub({ empty: ['channels'] });
  try {
    await openFresh('Аналитика');
    await page.locator('select').first().selectOption({ index: 1 });
    await page.getByText('Эффективность каналов').click();
    await expect(page.getByText('Нет данных о каналах доставки за выбранный период')).toBeVisible();
    await expect(page.locator('main')).not.toContainText(NAN);
  } finally {
    await analyticsStub({});
  }
  // С данными — каналы из API (PUSH: 4 200 отправлено в стабе).
  await page.getByRole('button', { name: '90 дн.' }).click();
  await expect(page.getByText('Данные каналов — из /analytics/channels (live API)')).toBeVisible();
  await expect(page.getByText(/^4\s200$/).first()).toBeVisible();
  await expect(page.locator('main')).not.toContainText(NAN);
});

test('аналитика: пустой ответ → «нет данных», а не демо-матрица и каналы (B10)', async () => {
  await analyticsStub({ empty: ['channels', 'segment-matrix'] });
  try {
    await openFresh('Аналитика');
    // Ещё не запрошенные фильтры: ответ из кэша react-query тест бы не проверил.
    await page.locator('select').nth(1).selectOption('young');
    await page.getByRole('button', { name: '90 дн.' }).click();
    await page.getByText('Эффективность каналов').click();
    await expect(page.getByText('Нет данных о каналах доставки за выбранный период')).toBeVisible();
    await page.getByText('Матрица сегмент × категория').first().click();
    await expect(page.getByText('Нет показов предложений за выбранный период')).toBeVisible();
    await expect(page.getByTestId('live-error')).toHaveCount(0);
  } finally {
    await analyticsStub({});
  }
});

test('дашборд: 500 /kpis → «ошибка загрузки» и «Повторить», без чужих цифр (B10)', async () => {
  await analyticsStub({ fail: ['kpis'] });
  try {
    await openFresh('Дашборд');
    // Ключ /kpis общий с аналитикой — берём ещё не запрошенный (кампания + 7 дн.).
    await page.locator('select').first().selectOption({ index: 1 });
    await page.getByRole('button', { name: '7 дн.' }).click();
    await expect(page.getByText('Сводные показатели не загрузились: сервер ответил ошибкой.')).toBeVisible();
    await expect(page.getByText('ошибка загрузки').first()).toBeVisible();
    await expect(page.getByText('1.2М')).toHaveCount(0);
  } finally {
    await analyticsStub({});
  }
  await page.getByTestId('live-error').first().getByRole('button', { name: 'Повторить' }).click();
  await expect(page.getByText('1.2М').first()).toBeVisible();
});

test('дашборд: тренд без базы — «—» с подписью периода, а не ▲1286% (B11)', async () => {
  await analyticsStub({ empty: ['kpis'] });
  try {
    await openFresh('Дашборд');
    await page.getByRole('button', { name: '90 дн.' }).click();
    const trend = page.getByTestId('stat-trend').first();
    await expect(trend).toContainText('—');
    await expect(trend).toContainText('vs пред. 90 дн.');
  } finally {
    await analyticsStub({});
  }
});

// ── B51: правка черновика не затирает то, чего нет в мастере ────────────────
test('правка черновика сохраняет каналы, шкалу ставок и точные децили (B51)', async () => {
  await page.locator('aside >> text=Кампании').first().click();
  await page.getByText('Кафе черновик с историей (live)').first().click();
  await page.getByRole('button', { name: 'Редактировать' }).click();
  for (let i = 0; i < 4; i++) await page.getByRole('button', { name: 'Далее →' }).click();
  const patch = page.waitForRequest(r => r.method() === 'PATCH'
    && /\/api\/campaigns\/campaigns\/[0-9a-f-]{36}$/.test(new URL(r.url()).pathname));
  await page.getByRole('button', { name: 'Сохранить черновик' }).click();
  const body = (await patch).postDataJSON();
  // Стаб: децили 5–6 (часть «массового» 5–8), POS, своя шкала, require_existing.
  expect(body.target_segment_ids).toEqual([5, 6]);
  expect(body.allowed_channels).toEqual(['POS']);
  expect(body.require_existing_behavior).toBe(true);
  expect(body.rate_tiers).toEqual([
    { min_amount: '0', max_amount: '1000', rate: '4.00' },
    { min_amount: '1000', rate: '6.00' },
  ]);
  await expect(page.getByText('Кампания обновлена')).toBeVisible();
});

// ── Клиенты ─────────────────────────────────────────────────────────────────
test('клиенты: карточка объясняет, почему не пришёл кэшбэк', async () => {
  await page.locator('aside >> text=Клиенты').first().click();
  const number = page.getByPlaceholder(/Номер в банке/);
  await expect(page.getByRole('button', { name: 'Найти' })).toBeDisabled();
  await number.fill('  client-777 ');
  await number.press('Enter');

  const profile = page.getByTestId('customer-profile');
  await expect(profile.getByText('Согласие отозвано')).toBeVisible();
  await expect(profile).toContainText('Ждёт выплаты75,00 ₽');
  await expect(profile).toContainText('Удержим после возвратов40,00 ₽');
  await expect(profile).toContainText('Отключил категорииРестораны');

  const refusals = page.getByTestId('customer-refusals');
  await expect(refusals).toContainText('Покупка tx-dead ждёт решения администратора');
  const refused = refusals.locator('tr', { hasText: 'tx-refused' });
  await expect(refused).toContainText('Условия кампании не выполнены');
  await expect(refused).toContainText('нет согласия на персональные предложения');

  const accruals = page.getByTestId('customer-accruals');
  await expect(accruals.locator('tr', { hasText: 'tx-pending' })).toContainText('Выплата 01.01.2099');
  const unpaid = accruals.locator('tr', { hasText: 'tx-refused-by-bank' });
  await expect(unpaid).toContainText('Пора выплатить');
  await expect(unpaid).toContainText('Банк не зачислил (реестр № 6), войдёт в следующий');
  const returned = accruals.locator('tr', { hasText: 'tx-returned' });
  await expect(returned).toContainText('Покупку вернули');
  await expect(returned).toContainText('Выплатили 40,00 ₽, разницу удержим из следующих выплат');
  await expect(page.getByTestId('customer-offers')).toContainText('tx-pending');
  await expect(page.getByTestId('customer-campaigns')).toContainText('нет согласия на персональные предложения');
});

test('клиенты: обезличивание — номер повторить, запрос виден и отменяется', async () => {
  const profile = page.getByTestId('customer-profile');
  await profile.getByRole('button', { name: 'Обезличить по заявлению' }).click();
  const confirm = page.getByRole('button', { name: 'Обезличить', exact: true });
  await expect(page.getByText('За клиентом 40,00 ₽ после возвратов')).toBeVisible();
  await page.getByPlaceholder('Например: заявление № 128').fill('заявление № 7');
  await page.getByPlaceholder('client-777').fill('client-77');
  await expect(confirm).toBeDisabled(); // номер не тот
  await page.getByPlaceholder('client-777').fill('client-777');
  await confirm.click();

  const notice = page.getByTestId('customer-erasure');
  await expect(notice).toContainText('после выплаты уже начисленного кэшбэка и решения по его покупкам на странице «Операции»');
  await expect(notice).toContainText('admin@bank.ru: заявление № 7');
  await expect(profile.getByRole('button', { name: 'Обезличить по заявлению' })).toHaveCount(0);

  await notice.getByRole('button', { name: 'Отменить запрос' }).click();
  await expect(notice).toHaveCount(0);
  await expect(profile.getByRole('button', { name: 'Обезличить по заявлению' })).toBeVisible();
});

test('клиенты: нет такого номера → так и сказано, прежней карточки не видно', async () => {
  await page.getByPlaceholder(/Номер в банке/).fill('client-000');
  await page.getByRole('button', { name: 'Найти' }).click();
  await expect(page.getByText('Клиента с номером «client-000» нет')).toBeVisible();
  await expect(page.getByTestId('customer-profile')).toHaveCount(0);
  // Без открытой карточки администратор видит журнал запросов.
  const log = page.getByTestId('customer-erasures');
  await expect(log.locator('tr', { hasText: 'client-777' })).toContainText('Отменён');
  await expect(log.locator('tr', { hasText: 'anon-99999999' })).toContainText('Обезличен');
});

test('клиенты: карточка не загрузилась → ошибка, а не «клиента нет»', async () => {
  const repair = await openWithFailure('Клиенты', '/customers/card');
  try {
    await page.getByPlaceholder(/Номер в банке/).fill('client-777');
    await page.getByRole('button', { name: 'Найти' }).click();
    await expect(page.getByText('Карточка не загрузилась')).toBeVisible();
    await expect(page.getByText(/Клиента с номером/)).toHaveCount(0);
  } finally {
    await repair();
  }
  await retryLive();
  await expect(page.getByTestId('customer-profile')).toBeVisible();
});

// ── Выплаты ─────────────────────────────────────────────────────────────────
test('выплаты: не загрузились → ошибка, а не «выплачивать нечего»', async () => {
  const repair = await openWithFailure('Выплаты', '/payouts');
  try {
    await expect(page.getByText('Выплаты не загрузились')).toBeVisible();
    await expect(page.getByText('Выплачивать пока нечего')).toHaveCount(0);
  } finally {
    await repair();
  }
  await retryLive();
  await expect(page.getByTestId('payout-due')).toContainText('1 300,00 ₽');
  await expect(page.getByTestId('payout-due')).toContainText('Удержано за возвраты40,00 ₽');
  await expect(page.getByTestId('payout-next')).toContainText('1 января к выплате добавится');
  await expect(page.getByTestId('payout-registers').locator('tr', { hasText: '№ 6' }))
    .toContainText('Не зачислено клиентам: 1, 30,00 ₽');
});

test('выплаты: реестр, файл для банка, отмена', async () => {
  await page.getByRole('button', { name: 'Сформировать реестр' }).click();
  const open = page.getByTestId('payout-open');
  await expect(open.getByText('Реестр № 7 ждёт зачисления')).toBeVisible();
  await expect(open).toContainText('за покупки до 1 декабря');
  await expect(page.getByTestId('payout-due')).toHaveCount(0);

  const saved = page.waitForEvent('download');
  await open.getByRole('button', { name: 'Скачать файл' }).click();
  const file = await saved;
  expect(file.suggestedFilename()).toBe('payout-7.csv');
  expect(await fs.readFile(await file.path(), 'utf-8'))
    .toBe('customer,amount,currency\r\nclient-777,1200.50,RUB\r\nclient-778,99.50,RUB\r\n');

  await open.getByRole('button', { name: 'Отменить реестр' }).click();
  await expect(page.getByText('Отменяйте, только если банк файл не получил')).toBeVisible();
  await page.getByRole('button', { name: 'Файл не отправляли, отменить' }).click();
  const cancelled = page.getByTestId('payout-registers').locator('tr', { hasText: '№ 7' });
  await expect(cancelled).toContainText('Отменён');
  await expect(cancelled.getByRole('button')).toHaveCount(0); // по нему заплатили бы дважды
  await expect(page.getByTestId('payout-due')).toContainText('1 300,00 ₽');
});

test('выплаты: зачислено всем, кроме названных; чужой номер не проходит', async () => {
  await page.getByRole('button', { name: 'Сформировать реестр' }).click();
  await page.getByRole('button', { name: 'Деньги зачислены' }).click();
  const refused = page.getByLabel(/Кому банк не зачислил/);
  await refused.fill('client-778, client-77');
  await page.getByRole('button', { name: 'Зачислены всем, кроме 2' }).click();
  await expect(page.getByRole('alert')).toHaveText('Этих номеров в файле нет: client-77. Ничего не изменилось.');

  await refused.fill(' client-778\n\nclient-778 ');
  const post = page.waitForRequest(r => r.method() === 'POST' && r.url().endsWith('/payouts/registers/8/confirm'));
  await page.getByRole('button', { name: 'Зачислены всем, кроме 1' }).click();
  expect((await post).postDataJSON()).toEqual({ refused: ['client-778'] });
  const done = page.getByTestId('payout-registers').locator('tr', { hasText: '№ 8' });
  await expect(done).toContainText('Зачислено');
  await expect(done).toContainText('Не зачислено клиентам: 1, 99,50 ₽');
  await expect(page.getByTestId('payout-due')).toContainText('99,50 ₽'); // войдёт в следующий
});

test('выплаты: реестр уже закрыл другой сотрудник', async () => {
  await page.getByRole('button', { name: 'Сформировать реестр' }).click();
  await page.getByRole('button', { name: 'Деньги зачислены' }).click();
  const login = await stubApi('/auth/login', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(STUB_USERS.admin),
  });
  const { access_token: token } = await login.json() as { access_token: string };
  const other = await stubApi('/payouts/registers/9/confirm', {
    method: 'POST', body: '{}',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
  });
  expect(other.status).toBe(200);
  await page.getByRole('button', { name: 'Зачислены всем' }).click();
  await expect(page.getByText('Реестр уже закрыл другой сотрудник')).toBeVisible();
  await expect(page.getByTestId('payout-open')).toHaveCount(0);
});

// ── Операции ────────────────────────────────────────────────────────────────
test('операции: не загрузились → ошибка, а не «таких покупок нет»', async () => {
  const repair = await openWithFailure('Операции', '/operations');
  try {
    await expect(page.getByText('Операции не загрузились')).toBeVisible();
    await expect(page.getByText('Таких покупок нет')).toHaveCount(0);
  } finally {
    await repair();
  }
  await retryLive();
  await expect(page.getByTestId('job-reconcile').getByText('Просрочено')).toBeVisible();
  await expect(page.getByTestId('job-load').getByText('В норме')).toBeVisible();
  await expect(page.getByTestId('job-history').getByText('Удаление истории Airflow')).toBeVisible();
  await expect(page.getByTestId('job-ml_training').getByText('Модель забракована')).toBeVisible();
  await expect(page.getByTestId('ops-unpaid').getByText('Всего к начислению: 450,00 ₽')).toBeVisible();
});

test('операции: видно, кто должен после возврата и сколько не с чего удержать', async () => {
  const debts = page.getByTestId('ops-debts');
  await expect(debts.getByText('Всего должны: 1 245,50 ₽, пока не с чего удержать: 1 000,00 ₽.')).toBeVisible();
  const row = debts.locator('tr', { hasText: 'client-owes-more' });
  await expect(row.locator('td').nth(2)).toHaveText('1 200,00 ₽');
  await expect(row.locator('td').nth(3)).toHaveText('200,00 ₽');
  await expect(row.locator('td').nth(4)).toHaveText('1 000,00 ₽');
  await expect(debts.getByRole('button')).toHaveCount(0); // только показывает
});

test('операции: начислить все → итог по каждой покупке, отказ остаётся с причиной', async () => {
  const unpaid = page.getByTestId('ops-unpaid');
  await unpaid.getByRole('button', { name: 'Начислить все (3)' }).click();
  await expect(page.getByText('Покупок: 3, кэшбэк на 450,00 ₽')).toBeVisible();
  const post = page.waitForRequest(r => r.method() === 'POST' && r.url().endsWith('/operations/requests'));
  await page.getByRole('button', { name: 'Начислить', exact: true }).last().click();
  expect((await post).postDataJSON()).toEqual({
    object: 'unpaid', action: 'retry', targets: ['tx-lost-1', 'tx-lost-2', 'tx-paused'], reason: null,
  });
  await expect(unpaid.getByText('начисляется…')).toHaveCount(3);
  // Итог страница узнаёт сама.
  await expect(unpaid.getByText('tx-lost-1')).toHaveCount(0, { timeout: 10_000 });
  await expect(unpaid.getByText('Не вышло: условия кампании сейчас не выполнены')).toBeVisible();
  const journal = page.getByTestId('ops-journal');
  await expect(journal.getByText('кэшбэк начислен')).toHaveCount(2);
  await expect(journal.getByText('Не вышло')).toBeVisible();
});

test('операции: закрыть можно только с причиной', async () => {
  const unpaid = page.getByTestId('ops-unpaid');
  await unpaid.getByRole('button', { name: 'Закрыть' }).click();
  const close = page.getByRole('button', { name: 'Закрыть без обработки' });
  await expect(close).toBeDisabled();
  await page.getByPlaceholder('Например: кампания стояла на паузе').fill(' пауза ');
  await close.click();
  await expect(unpaid.getByText('Таких покупок нет')).toBeVisible();
  await expect(page.getByTestId('ops-journal').getByText('Причина: пауза')).toBeVisible();
});

test('операции: ошибочное закрытие отменяется в журнале', async () => {
  const journal = page.getByTestId('ops-journal');
  const undo = journal.getByRole('button', { name: 'Отменить закрытие' });
  await expect(undo).toHaveCount(1); // начисленное не отменить
  const post = page.waitForRequest(r => r.method() === 'POST' && r.url().endsWith('/operations/requests'));
  await undo.click();
  expect((await post).postDataJSON()).toEqual({
    object: 'unpaid', action: 'reopen', targets: ['tx-paused'], reason: null,
  });
  await expect(page.getByText('✓ Возвращено в список')).toBeVisible();
  await expect(page.getByTestId('ops-unpaid').getByText('tx-paused')).toBeVisible();
  await expect(journal.getByText('Покупка без кэшбэка: отменить закрытие')).toBeVisible();
  await expect(undo).toHaveCount(0);
});

test('операции: файл ETL закрывается и возвращается не сразу', async () => {
  const files = page.getByTestId('ops-files');
  const undo = page.getByTestId('ops-journal').getByRole('button', { name: 'Отменить закрытие' });
  await files.getByRole('button', { name: 'Закрыть' }).click();
  await page.getByPlaceholder('Например: кампания стояла на паузе').fill('не тот файл');
  await page.getByRole('button', { name: 'Закрыть без обработки' }).click();
  await expect(files.getByText('закрывается…')).toBeVisible();
  await expect(files.getByText('Отложенных записей нет')).toBeVisible({ timeout: 10_000 });
  await undo.click();
  await expect(page.getByText('Вернём в течение 5 минут')).toBeVisible();
  await expect(files.getByText('rejected_a.jsonl')).toBeVisible({ timeout: 10_000 });
  await expect(undo).toHaveCount(0);
});

test('операции: действие никто не исполняет → страница говорит, где смотреть', async () => {
  const overview = (url: URL) => url.pathname.endsWith('/operations');
  await page.route(overview, async route => {
    if (route.request().method() !== 'GET') return route.fallback();
    const response = await route.fetch();
    const body = await response.json();
    body.requests[0] = {
      ...body.requests[0], object: 'quarantine', status: 'PENDING', stuck: true,
      result: null, finished_at: null, can_reopen: false,
    };
    return route.fulfill({ response, json: body });
  });
  try {
    await page.locator('aside >> text=Кампании').first().click();
    await page.locator('aside >> text=Операции').first().click();
    const journal = page.getByTestId('ops-journal');
    await expect(journal.getByText('Ждёт слишком долго')).toBeVisible();
    await expect(journal.getByText('Проверьте в Airflow запуски cashback_operations')).toBeVisible();
  } finally {
    await page.unroute(overview);
  }
  // Опрос вернёт настоящее состояние.
  await expect(page.getByText('Ждёт слишком долго')).toHaveCount(0, { timeout: 10_000 });
});

test('операции: сообщение уже закрыл другой администратор', async () => {
  const letters = page.getByTestId('ops-letters');
  await expect(letters.getByText('Не удалось прочитать')).toBeVisible();
  const login = await stubApi('/auth/login', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(STUB_USERS.admin),
  });
  const { access_token: token } = await login.json() as { access_token: string };
  const other = await stubApi('/operations/requests', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` },
    body: JSON.stringify({
      object: 'dead_letter', action: 'close', targets: ['0:43@1766224800456'], reason: 'мусор',
    }),
  });
  expect(other.status).toBe(201);
  await letters.locator('tr', { hasText: 'Не удалось прочитать' })
    .getByRole('button', { name: 'Обработать снова' }).click();
  await expect(page.getByText('Уже разобрано или в работе')).toBeVisible();
  await expect(letters.getByText('Не удалось прочитать')).toHaveCount(0);
  await expect(letters.getByText('transaction_id: tx-dead')).toBeVisible();
  await expect(page.getByTestId('ops-journal').getByText('сообщение 0:43')).toBeVisible();
});

// ── Журнал действий сотрудников ─────────────────────────────────────────────
test('журнал: не загрузился → ошибка, а не «действий нет»', async () => {
  const repair = await openWithFailure('Журнал', '/journal');
  try {
    await expect(page.getByText('Журнал не загрузился')).toBeVisible();
    await expect(page.getByText('Таких действий нет')).toHaveCount(0);
  } finally {
    await repair();
  }
  await retryLive();
  await expect(page.getByRole('cell', { name: 'Права роли изменены' })).toBeVisible();
});

test('журнал: что изменилось — словами, а не кодами', async () => {
  const row = (title: string) => page.locator('tbody tr', { hasText: title });
  const edited = row('Черновик изменён');
  await expect(edited).toContainText('Весенний кэшбэк');
  await expect(edited).toContainText('Категории: добавлено — АЗС; убрано — Рестораны');
  await expect(edited).toContainText('Сегменты: добавлено — Молодежь');
  await expect(edited).toContainText('Дневной лимит: 5 000,00 ₽');
  await expect(edited).toContainText('Контрольная группа: 10% → 20%');
  await expect(edited).toContainText('Ставки по сумме покупки: изменено');
  await expect(row('Возвращена на доработку')).toContainText('Причина: Бюджет не согласован');
  await expect(row('Права роли изменены')).toContainText('АналитикВыплаты — реестры и зачисление: нет → да');
  await expect(row('Учётка изменена')).toContainText('Роль: Аналитик → Маркетолог');
  await expect(row('Одноразовый код сброшен')).toContainText('командой');
  await expect(row('Открыта карточка клиента')).toContainText('Елена Морозоваsupport@bank.ru');
});

test('журнал: более ранние действия, фильтр и поиск', async () => {
  const rows = page.locator('tbody tr');
  const earlier = page.getByRole('button', { name: 'Показать более ранние' });
  await expect(rows).toHaveCount(50);
  await earlier.click();
  await expect(rows).toHaveCount(58);
  await expect(earlier).toHaveCount(0);

  await page.getByLabel('Действия').selectOption('Данные клиентов');
  await expect(rows).toHaveCount(1);
  await page.getByLabel('Действия').selectOption('Все действия');
  const search = page.getByPlaceholder('Сотрудник, кампания или номер клиента');
  await search.fill('весенний');
  await search.press('Enter');
  await expect(rows).toHaveCount(2);
  await search.fill('нет такого');
  await page.getByRole('button', { name: 'Найти' }).click();
  await expect(page.getByText('Таких действий нет')).toBeVisible();
});

test('logout возвращает на страницу логина; в live нет демо-переключателя (фаза 27)', async () => {
  await page.locator('header').getByText('Аристарх').click();
  // В live профиль-меню (Выйти), а не демо-переключатель ролей.
  await expect(page.getByText('Сменить роль (демо)')).toHaveCount(0);
  await page.getByText('Выйти').click();
  await expect(page.locator('input[type="email"]')).toBeVisible();
});

test('итог: ни одной console-ошибки за live-сессию', async () => {
  // «Failed to load resource» (напр. намеренный 404-lookup) — ожидаемый
  // сетевой шум, не дефект страницы.
  expect(unexpectedErrors(errors)).toEqual([]);
  // B23: «резерв» бюджета убран — UI его не вызывает.
  expect(apiCalls.filter(c => c.includes('/budget/check'))).toEqual([]);
});
