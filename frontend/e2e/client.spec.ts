/**
 * Страница клиента (/client/) против стаба mobile_api (stub_mobile.py).
 */
import { expect, test, type Locator, type Page } from '@playwright/test';
import type { ChildProcess } from 'node:child_process';
import {
  MOBILE_STUB, MOBILE_STUB_PATH, collectErrors, startStub, stopStub, unexpectedErrors,
} from './utils';

test.use({ viewport: { width: 390, height: 844 }, locale: 'ru-RU' });

const CUSTOMER = '0b6f1a52-6a0e-4c55-9d5c-1f2f5a7c0001';
let stub: ChildProcess;
let errors: string[];

test.beforeAll(async () => { stub = await startStub(MOBILE_STUB, MOBILE_STUB_PATH); });
test.afterAll(async () => { await stopStub(stub, MOBILE_STUB); });
test.beforeEach(async ({ page }) => {
  await fetch(`${MOBILE_STUB}/__stub/reset`);
  errors = collectErrors(page);
});
test.afterEach(() => { expect(unexpectedErrors(errors)).toEqual([]); });

const control = (values: Record<string, unknown>) =>
  fetch(`${MOBILE_STUB}/__stub/set`, { method: 'POST', body: JSON.stringify(values) });

async function requests(): Promise<string[]> {
  return (await (await fetch(`${MOBILE_STUB}/__stub/state`)).json()).requests;
}

/** Токен, какой выпустил бы банк (подпись проверяет сервис, у стаба её нет). */
function bankToken(ttlSeconds = 3600): string {
  const part = (value: unknown) => Buffer.from(JSON.stringify(value)).toString('base64url');
  const exp = Math.floor(Date.now() / 1000) + ttlSeconds;
  return `${part({ alg: 'none' })}.${part({ sub: CUSTOMER, exp })}.stub`;
}

const open = (page: Page) => page.goto(`/client/#token=${bankToken()}`);
const section = (page: Page, title: string): Locator =>
  page.locator('section', { has: page.getByRole('heading', { name: title, level: 2 }) });
const cards = (page: Page, title: string) => section(page, title).getByRole('listitem');
const card = (page: Page, title: string, category: string) =>
  cards(page, title).filter({ hasText: category });
/** Пробелы в суммах и датах — неразрывные; сравниваем как обычные. */
const text = async (locator: Locator) => (await locator.innerText()).replace(/\s+/g, ' ');

// ── Вход ─────────────────────────────────────────────────────────────────────
test('стенд: клиента выбирают из списка или по номеру и могут сменить', async ({ page }) => {
  await page.goto('/client/');
  expect(await text(page.getByRole('button', { name: /demo_00000007/ })))
    .toContain('ждёт выплаты 1 234,50 ₽, выплачено 820 ₽');

  await page.getByLabel('Или введите номер клиента').fill('4400123');
  await page.getByRole('button', { name: 'Войти' }).click();
  await expect(page.getByRole('alert')).toHaveText(/Такого клиента на стенде нет/);

  await page.getByRole('button', { name: /demo_00000007/ }).click();
  await expect(section(page, 'Для вас')).toBeVisible();
  await page.getByRole('button', { name: 'Сменить клиента' }).click();
  await expect(page.getByRole('button', { name: /demo_00000007/ })).toBeVisible();
  await page.reload();
  await expect(page.getByRole('button', { name: /demo_00000007/ })).toBeVisible();
});

test('рабочая система: без ссылки банка войти нельзя', async ({ page }) => {
  await control({ demo_login: false });
  await page.goto('/client/');
  await expect(page.getByText('Откройте раздел «Кэшбэк» в приложении банка')).toBeVisible();
  await expect(page.getByRole('button')).toHaveCount(0);
  await expect(page.getByRole('textbox')).toHaveCount(0);
});

test('ссылка банка: токен не остаётся в адресе, сеанс переживает обновление', async ({ page }) => {
  await open(page);
  await expect(section(page, 'Для вас')).toBeVisible();
  expect(page.url()).not.toContain('token');
  await expect(page.getByRole('button', { name: 'Сменить клиента' })).toHaveCount(0);

  await page.getByRole('link', { name: 'История' }).click();
  await expect(section(page, 'Начисления')).toBeVisible();
  await page.reload();
  await expect(section(page, 'Начисления')).toBeVisible(); // та же вкладка
  await page.goBack();
  await expect(section(page, 'Для вас')).toBeVisible();
});

test('токен истёк, пока страница была открыта: просит войти заново', async ({ page }) => {
  await open(page);
  await expect(section(page, 'Для вас')).toBeVisible();
  await page.evaluate(token => {
    const key = 'cashback.client.session';
    sessionStorage.setItem(key, JSON.stringify({ ...JSON.parse(sessionStorage.getItem(key)!), token }));
  }, bankToken(-1));
  await page.reload();
  await expect(page.getByText('Сеанс закончился')).toBeVisible();
  expect(await page.evaluate(() => sessionStorage.length)).toBe(0);
});

test('битая ссылка не открывает прежнего клиента', async ({ page }) => {
  await open(page);
  await expect(section(page, 'Для вас')).toBeVisible();
  await page.goto('about:blank');
  await page.goto('/client/#token=garbage');
  await expect(page.getByRole('heading', { name: 'Мой кэшбэк' })).toBeVisible();
  await expect(section(page, 'Для вас')).toHaveCount(0);
});

// ── Предложения ──────────────────────────────────────────────────────────────
test('видно, когда и сколько придёт, что действует и что предлагают', async ({ page }) => {
  await open(page);
  await expect(cards(page, 'Для вас')).toHaveCount(3);

  const now = new Date();
  const next = new Date(now.getFullYear(), now.getMonth() + 1, 1)
    .toLocaleDateString('ru-RU', { day: 'numeric', month: 'long' });
  const payout = await text(page.getByRole('region', { name: 'Ближайшая выплата' }));
  expect(payout).toContain(`Придёт ${next}, за вычетом возвратов 1 234,50 ₽`);
  expect(payout).toContain('Выплачено за всё время 820 ₽');
  expect(payout).toContain('Вычтем за возвращённые покупки 90 ₽');

  expect(await text(card(page, 'Действуют сейчас', 'Такси')))
    .toMatch(/5% Оплатите картой одну покупку до .+\. Не больше 100 ₽ за покупку\./);

  // Сначала подобранное сейчас, в порядке подбора; потом оставшееся с прошлого раза.
  const shown = await cards(page, 'Для вас').getByRole('heading').allInnerTexts();
  expect(shown.map(s => s.split('\n')[0])).toEqual(['Рестораны', 'Продукты', 'Книги']);
  expect(await text(card(page, 'Для вас', 'Рестораны')))
    .toContain('7% На одну покупку от 500 ₽. Не больше 300 ₽ за покупку и 1 500 ₽ в месяц.');
  expect(await text(card(page, 'Для вас', 'Продукты'))).toMatch(/3,5% На одну покупку\. До /);
  expect(await text(card(page, 'Для вас', 'Книги'))).toContain('Не больше 2 000 ₽ в месяц.');
});

test('срок наступил, а зачисление не подтверждено — деньги переводят', async ({ page }) => {
  const now = new Date();
  const first = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-01`;
  await page.route('**/cashback/balance/**', async route => {
    const response = await route.fetch();
    const body = await response.json();
    body.upcoming_payouts.unshift({ payout_date: first, amount: '70.00' });
    body.refund_debt = '0.00';
    await route.fulfill({ response, json: body });
  });
  await page.route('**/cashback/history/**', async route => {
    const response = await route.fetch();
    const body = await response.json();
    body.items[0].payout_date = first;
    await route.fulfill({ response, json: body });
  });
  await open(page);
  const payout = page.getByRole('region', { name: 'Ближайшая выплата' });
  await expect(payout.getByText('Переводим, придёт в ближайшие дни')).toBeVisible();
  expect(await text(payout)).toMatch(/70 ₽ и 1 234,50 ₽ — 1 [а-я]+/);
  await page.getByRole('link', { name: 'История' }).click();
  await expect(page.getByText('Переводим', { exact: true })).toHaveCount(1);
});

test('принятое, которое не сработает, стоит отдельно и с причиной', async ({ page }) => {
  await open(page);
  await expect(cards(page, 'Действуют сейчас')).toHaveCount(1);
  await expect(cards(page, 'Сейчас не действуют')).toHaveCount(1);
  expect(await text(card(page, 'Сейчас не действуют', 'Одежда')))
    .toMatch(/6% Не сработает: у акции закончился бюджет\.$/);
});

test('принять, отложить, отказаться', async ({ page }) => {
  await open(page);
  const toast = page.getByRole('status');

  await card(page, 'Для вас', 'Рестораны').getByRole('button', { name: 'Принять' }).click();
  await expect(toast).toHaveText('Готово: 7% на покупку в категории «Рестораны».');
  await expect(card(page, 'Действуют сейчас', 'Рестораны')).toBeVisible();
  await expect(cards(page, 'Для вас')).toHaveCount(2);

  await card(page, 'Для вас', 'Продукты').getByRole('button', { name: 'Позже' }).click();
  await expect(toast).toHaveText(/^Напомним \d+ [а-я]+\.$/);
  await expect(cards(page, 'Для вас')).toHaveCount(1);

  await card(page, 'Для вас', 'Книги').getByRole('button', { name: 'Не интересно' }).click();
  await expect(toast).toHaveText('Хорошо, это предложение больше не покажем.');
  await expect(page.getByText('Новых предложений пока нет')).toBeVisible();

  // Каждый подбор расходует дневной предел показов: он один на открытие.
  await page.getByRole('link', { name: 'История' }).click();
  await page.getByRole('link', { name: 'Предложения' }).click();
  await expect(card(page, 'Действуют сейчас', 'Рестораны')).toBeVisible();
  const picks = (await requests()).filter(r => r === `GET /v1/mobile/recommendations/${CUSTOMER}`);
  expect(picks).toHaveLength(1);
});

for (const [status, detail, message] of [
  [409, 'another accepted offer in this category is still active',
    'В этой категории у вас уже действует предложение.'],
  [409, 'recommendation already responded (status=ACCEPTED)',
    'На это предложение вы уже ответили.'],
  [409, 'the campaign of this offer is not available now',
    'Принять уже нельзя: акция сейчас недоступна.'],
  [410, 'recommendation expired', 'Срок этого предложения закончился.'],
  [503, 'offer activation is temporarily unavailable, retry',
    'Не получилось сохранить ответ. Попробуйте ещё раз.'],
] as const) {
  test(`отказ ${status} «${detail}» объясняется словами`, async ({ page }) => {
    await open(page);
    await expect(cards(page, 'Для вас')).toHaveCount(3);
    await control({ respond: status, respond_detail: detail });
    const before = (await requests()).filter(r => r.includes('/offers/')).length;
    await card(page, 'Для вас', 'Книги').getByRole('button', { name: 'Принять' }).click();
    await expect(page.getByRole('status')).toHaveText(message);
    await expect(card(page, 'Действуют сейчас', 'Книги')).toHaveCount(0);
    // Список перечитан: предложение могло закончиться, пока страница была открыта.
    await expect.poll(async () =>
      (await requests()).filter(r => r.includes('/offers/')).length).toBeGreaterThan(before);
  });
}

test('подбор не работает — прежние предложения на месте, подбор можно повторить', async ({ page }) => {
  await control({ recommendations: 503 });
  await open(page);
  await expect(page.getByRole('alert')).toContainText('Новые предложения сейчас не подобрать.');
  await expect(card(page, 'Действуют сейчас', 'Такси')).toBeVisible();
  await expect(cards(page, 'Для вас')).toHaveCount(1);

  await control({ recommendations: 200 });
  await page.getByRole('button', { name: 'Повторить' }).click();
  await expect(cards(page, 'Для вас')).toHaveCount(3);
  await expect(page.getByRole('alert')).toHaveCount(0);
});

test('сбой одного запроса не прячет остальное', async ({ page }) => {
  await control({ broken: ['/cashback/balance/', '/notifications/'] });
  await open(page);
  await expect(cards(page, 'Для вас')).toHaveCount(3);
  await expect(page.getByRole('alert')).toContainText('Не удалось узнать сумму выплаты.');
  await page.getByRole('link', { name: 'История' }).click();
  await expect(cards(page, 'Начисления')).toHaveCount(4);
  await expect(page.getByRole('alert')).toContainText('Не удалось загрузить сообщения.');
  await control({ broken: [] });
  await page.getByRole('button', { name: 'Повторить' }).click();
  await expect(cards(page, 'Сообщения')).toHaveCount(2);
});

// ── История и категории ──────────────────────────────────────────────────────
test('история объясняет, что с каждой покупкой и почему кэшбэка меньше', async ({ page }) => {
  await open(page);
  await page.getByRole('link', { name: 'История' }).click();
  await expect(cards(page, 'Начисления')).toHaveCount(4);

  expect(await text(card(page, 'Начисления', 'Рестораны')))
    .toMatch(/Покупка на 4 200 ₽ .+ \+294 ₽ Придёт 1 [а-я]+$/);
  expect(await text(card(page, 'Начисления', 'Продукты')))
    .toMatch(/Вернули 400 ₽, кэшбэк уменьшен \+21 ₽/);
  expect(await text(card(page, 'Начисления', 'Электроника'))).toMatch(/ 0 ₽ Покупку вернули$/);
  expect(await text(card(page, 'Начисления', 'Такси'))).toMatch(/\+32 ₽ Выплачено 1 [а-я]+$/);

  // Покупки, за которые кэшбэка нет, и почему.
  await expect(cards(page, 'Без кэшбэка')).toHaveCount(2);
  expect(await text(cards(page, 'Без кэшбэка').nth(0)))
    .toMatch(/^Рестораны Покупка на 250 ₽, .+ Кэшбэк — за покупку от 500 ₽\.$/);
  expect(await text(cards(page, 'Без кэшбэка').nth(1))).toMatch(/ У акции закончился бюджет\.$/);

  // Предложения среди сообщений не повторяются: у них своя вкладка.
  await expect(cards(page, 'Сообщения')).toHaveCount(2);
  expect(await text(cards(page, 'Сообщения').nth(0))).toContain(
    'Вы вернули 1 800 ₽ за покупку «Мебель», поэтому кэшбэк стал меньше на 90 ₽. '
    + 'Он уже был выплачен: 90 ₽ вычтем из следующих выплат.');
  expect(await text(cards(page, 'Сообщения').nth(1))).toContain('Пришёл кэшбэк 820 ₽ за 3 покупки.');
});

test('выключенная категория пропадает из предложений и возвращается', async ({ page }) => {
  await open(page);
  await expect(cards(page, 'Для вас')).toHaveCount(3);
  const books = page.getByRole('switch', { name: 'Книги' });

  await page.getByRole('link', { name: 'Категории' }).click();
  await expect(books).toBeChecked();
  await books.click();
  await expect(books).not.toBeChecked();
  await page.getByRole('link', { name: 'Предложения' }).click();
  await expect(cards(page, 'Для вас')).toHaveCount(2);

  await page.getByRole('link', { name: 'Категории' }).click();
  await expect(books).not.toBeChecked();
  await books.click();
  await page.getByRole('link', { name: 'Предложения' }).click();
  await expect(cards(page, 'Для вас')).toHaveCount(3);
});

test('категорию не удалось сохранить — переключатель возвращается', async ({ page }) => {
  await open(page);
  await page.getByRole('link', { name: 'Категории' }).click();
  const taxi = page.getByRole('switch', { name: 'Такси' });
  await expect(taxi).toBeChecked();
  await control({ broken: ['/excluded/'] });
  await taxi.click();
  await expect(page.getByRole('status')).toHaveText(/Не удалось изменить категорию «Такси»/);
  await expect(taxi).toBeChecked();
});

// ── Страница в целом ─────────────────────────────────────────────────────────
test('узкий экран не прокручивается вбок', async ({ page }) => {
  await page.setViewportSize({ width: 320, height: 640 });
  const overflow = () => page.evaluate(() =>
    document.documentElement.scrollWidth - document.documentElement.clientWidth);
  await page.goto('/client/');
  await expect(page.getByRole('button', { name: /demo_00000007/ })).toBeVisible();
  expect(await overflow(), 'вход').toBe(0);
  await page.getByRole('button', { name: /demo_00000007/ }).click();
  for (const [tab, title] of [['Предложения', 'Для вас'], ['История', 'Начисления'],
                              ['Категории', 'О чём предлагать']]) {
    await page.getByRole('link', { name: tab }).click();
    await expect(cards(page, title).first()).toBeVisible();
    expect(await overflow(), tab).toBe(0);
  }
});

test('клиенту не приходит код админки и её API', async ({ page }) => {
  const loaded: string[] = [];
  page.on('request', r => loaded.push(new URL(r.url()).pathname));
  await open(page);
  await expect(section(page, 'Для вас')).toBeVisible();
  const scripts = loaded.filter(p => p.endsWith('.js')).map(p => p.replace(/^.*\/|-[\w-]{8}\.js$/g, ''));
  expect(scripts).toContain('client');
  expect(scripts).not.toContain('main');
  expect(scripts).not.toContain('recharts');
  expect(loaded.filter(p => p.startsWith('/api/') && !p.startsWith('/api/mobile/'))).toEqual([]);
});
