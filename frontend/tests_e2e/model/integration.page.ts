import type { Page } from '@playwright/test';

export class IntegrationPage {
  constructor(private readonly page: Page) {}

  async gotoList(): Promise<void> {
    await this.page.goto('/integrations');
    await this.page.getByRole('heading', { name: /Integration/i }).waitFor({ state: 'visible' });
  }

  /**
   * Open the catalog (/integrations) and wait until it has what its cards are
   * drawn from: the provider catalog and the viewer's own integrations. The
   * card wait that follows then measures the render alone, never a navigation,
   * a lazy chunk or a redirect (#5373).
   */
  async gotoCatalog(): Promise<void> {
    const read = (path: string) => this.page.waitForResponse(
      (response) => new URL(response.url()).pathname === path && response.ok(),
    );
    await Promise.all([
      read('/api/v1/integrations/catalog'),
      read('/api/v1/integrations'),
      this.page.goto('/integrations'),
    ]);
  }

  /** Switch the list page between the catalog grid and the instance table. */
  async setViewMode(mode: 'grid' | 'list'): Promise<void> {
    await this.page.getByRole('button', { name: mode === 'grid' ? 'Grid view' : 'List view' }).click();
  }

  /**
   * Pick a provider by display name on the catalog, landing on the creation
   * form.
   *
   * Call it after gotoCatalog(): starting from /integrations/new without a
   * provider adds a lazy page, a catalog read and a redirect before the first
   * card, which a loaded merge-queue shard did not fit in the card wait below
   * (#5373). A provider the viewer already runs opens what they have rather
   * than a blank form, so creating another one goes through that card's own
   * "Add another".
   */
  async selectProvider(displayName: string): Promise<void> {
    // The catalog's data is in (gotoCatalog); wait for its first card to render.
    await this.page.getByTestId('provider-card').first().waitFor({ state: 'visible', timeout: 10_000 });

    const searchInput = this.page.getByPlaceholder(/[Ss]earch (the marketplace|integrations)/i);
    const providerLabel = this.page.getByText(displayName, { exact: true }).first();
    if (await searchInput.isVisible()) {
      await searchInput.fill(displayName);
      // Wait for the provider card to appear in the filtered results.
      await providerLabel.waitFor({ state: 'visible' });
    }

    const card = this.page
      .getByTestId('provider-card')
      .filter({ has: this.page.getByText(displayName, { exact: true }) })
      .first();
    const addAnother = card.getByRole('button', { name: /Add another/i });
    if (await addAnother.count() > 0) await addAnother.click();
    else await card.click();

    // The click navigates to the creation form of that provider; wait for the
    // navigation first, then for the form step to render.
    await this.page.waitForURL(/\/integrations\/new\?provider=/);
    await this.page.getByPlaceholder(/e\.g\. My/i).waitFor({ state: 'visible', timeout: 10_000 });
  }

  async fillName(name: string): Promise<void> {
    // Placeholder is dynamic: "e.g. My HubSpot" etc. depending on the selected provider.
    await this.page.getByPlaceholder(/e\.g\. My/i).fill(name);
  }

  async fillApiKey(key: string): Promise<void> {
    await this.page.getByPlaceholder(/Paste API key/i).first().fill(key);
  }

  async clickSave(): Promise<void> {
    await this.page.getByRole('button', { name: 'Create integration' }).click();
  }

  async waitForSave(): Promise<void> {
    // Integration creation navigates to the list page (/integrations), not a detail URL.
    await this.page.waitForURL((url) => !url.toString().includes('/integrations/new'));
  }

  async waitForDetail(): Promise<void> {
    await this.page.waitForURL(/\/integrations\/.{10,}/);
  }

  async deleteCurrentIntegration(): Promise<void> {
    await this.page.getByRole('button', { name: /delete|Delete/i }).first().click();
    await this.page.getByRole('button', { name: 'Delete' }).click();
    await this.page.waitForURL(/\/integrations(\?vis=[a-z]+)?$/);
  }
}
