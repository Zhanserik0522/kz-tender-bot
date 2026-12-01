const { chromium } = require("playwright-core");

async function main() {
  const browser = await chromium.launch({ channel: "msedge", timeout: 15000 });
  try {
    const context = await browser.newContext({ locale: "ru-RU" });
    const rows = new Map();
    for (const pageNumber of [1, 2, 3]) {
      const page = await context.newPage();
      try {
        const url = process.argv[2].replace(/([?&]page=)\d+$/, (_, prefix) => prefix + pageNumber);
        await page.goto(url, { waitUntil: "domcontentloaded", timeout: 15000 });
        const cards = page.locator(".m-found-item:visible");
        await cards.first().waitFor({ timeout: 15000 });
        const pageRows = await cards.evaluateAll(items => items.map(card => ({
          number: card.querySelector(".m-found-item__num")?.textContent.trim(),
          title: card.querySelector(".m-found-item__title")?.textContent.trim(),
        })).filter(row => row.number && row.title));
        if (!pageRows.some(row => !rows.has(row.number))) {
          throw new Error("Страница " + pageNumber + " не вернула новых номеров лотов");
        }
        for (const row of pageRows) rows.set(row.number, row);
      } finally {
        await page.close();
      }
    }
    console.log(JSON.stringify([...rows.values()]));
  } finally {
    await browser.close();
  }
}

main().catch(error => {
  console.error(error.message.split("\n")[0]);
  process.exitCode = 1;
});
