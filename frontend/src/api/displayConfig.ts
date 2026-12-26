/**
 * Display configuration for number and currency formatting.
 *
 * DISPLAY_LOCALE: BCP-47 locale string used for Intl.NumberFormat.
 *   Change this when the platform ships multi-locale number formatting.
 *
 * DEFAULT_CURRENCY: the built-in default of the `locale.currency` setting
 *   (shared/schemas/locale_codes.py). A model's own currency arrives on the
 *   model as `display_currency` (Bug-7189 / Bug-6660); this value is used only
 *   while the model has not loaded yet.
 */

export const DISPLAY_LOCALE = "en-US";
export const DEFAULT_CURRENCY = "USD";
