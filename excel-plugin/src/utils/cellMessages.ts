import { previewReason } from './serviceFailure';

/**
 * Every message the add-in authors for a CELL, in one place (Bug-9910).
 *
 * The custom-functions runtime cannot show UI. A failure reaches the user as an
 * Excel error cell whose tooltip carries a single line of text, so that line is
 * the entire explanation the user gets.
 *
 * `functions.ts` used to decide which lines were safe to show by matching each
 * message against a hand-maintained list of prefixes. Anything unmatched was
 * replaced with "An error occurred. Check the Tessallite panel for details." —
 * which tells the user nothing, and which the panel does not elaborate on
 * either. That list needed extending every time a message was added, and it was
 * not extended, five times running:
 *
 *   Bug-8712  "Published model unavailable"  — the fail-closed deploy message
 *   Bug-9749  "Request timed out"            — the request ceiling
 *   Bug-9759  the date-variant reason        — a curated server 422
 *   Bug-9880  "Row-level security: ..."      — the deny-all explanation
 *   Bug-9910  "Unknown column: 'x' in ..."   — a refused measure
 *
 * Each was found live, by a user or a harness, as an unexplained cell. So the
 * membership test no longer guesses from the text: a message the add-in wrote
 * is safe BECAUSE it is defined here, and `functions.ts` constructs its errors
 * from these constants. `cellMessageContract.test.ts` fails if a message is
 * constructed anywhere else in the runtime.
 *
 * Translations stay local: the formulas bundle must not pull in the pane's
 * i18n machinery (see docs/architecture/architecture_excel-custom-functions-runtime.md).
 */

export const CELL_MESSAGES = {
  /** This workbook has no signed-in session. */
  notSignedIn: 'Not signed in. Open the Tessallite panel and sign in first.',
  noProfile: 'No active connection profile. Select a connection in the Tessallite panel.',
  /** Raised by sign-out; the panel offers Retry, so no cell shows it. */
  sessionRemovalFailed: 'The sign-in could not be removed. Try signing out again.',
  recalcUnavailable: 'Excel recalculation is unavailable. Worksheet values have not been refreshed.',
  noModelSelected:
    'No model selected. Open the Tessallite panel and select a project/model.',
  contextUnavailable:
    'Excel could not read the Tessallite session context. Re-open the Tessallite '
    + 'panel and recalculate. If the problem remains, restart Excel.',
  /**
   * The formula names a model the pane is not connected to. Fails CLOSED: the
   * runtime must never answer a formula with another model's number.
   */
  formulaModelMismatch:
    'Formula model does not match the selected model. Open the Tessallite '
    + 'panel and select the model named in the formula.',

  listContext: 'Select the original model, persona and fact group to refresh this list.',
  listSize: 'List size changed. Preview and reinsert the list.',
  listReferences: 'Some members cannot be identified. Check the selected dimension and list values.',
  listIncomplete: 'The complete list could not be retrieved. Check the list size and try again.',
  sessionExpired: 'Session expired. Re-open the Tessallite panel and sign in.',
  accessDenied: 'Access denied. Check your persona or ask an administrator for access.',
  rowSecurity: 'Row security blocked this query. Ask a modeller to check the access rules.',
  combination: 'These fields cannot be combined. Select different fields in the formula.',
  notFound: 'Resource not found. Check the model and the published names in the Tessallite panel.',
  /**
   * Bug-8712: DEPLOYED_SNAPSHOT_INVALID. There is no published definition this
   * function is allowed to serve, and falling back to the live draft is the
   * leak Bug-8384 closed. Naming the remedy is the whole point of the message.
   */
  publishedModelUnavailable:
    'Published model unavailable. Deploy the model again from the model builder.',
  serverError: 'Server error. Try again later.',
  kpiEvaluationFailed: 'KPI evaluation failed. Check the KPI in the Tessallite panel and recalculate.',
  kpiUnavailable: 'This KPI is unavailable in the current published scope.',
  badRequest: 'Invalid request. Check the formula arguments and filters.',
  tooLarge: 'Request too large. Select fewer fields or narrow the filters.',
  rateLimited: 'Too many requests. Wait a moment, then recalculate.',
  sourceError: 'The source could not answer the query. Check the selected fields and filters.',
  unavailable: 'Service temporarily unavailable. Try again later.',
  dateRequired: 'This measure needs a date field on the report. Add a year or month.',
  unknownField: 'Field unavailable. Check the model and field names.',
  invalid: 'Invalid query. Check the Tessallite panel for available fields and filters.',
  requestFailed: 'Request failed. Check the Tessallite panel and try again.',
  /**
   * Bug-9749: the wall-clock ceiling on one request. Without it the promise
   * never settles and the cell sits at #GETTING_DATA forever; without the
   * message the user cannot tell a stalled transport from a bad formula.
   */
  requestTimedOut:
    'Request timed out. The Tessallite server did not respond. Check the '
    + 'connection in the Tessallite panel.',
  /**
   * Bug-8453 / Bug-9880: row security denied this caller every row. This is a
   * governed, expected outcome — the cell must say so, because the alternative
   * reading (a business figure of zero) is a wrong number the user would chart
   * and forward.
   */
  rowSecurityDenyAll:
    'Row-level security: your permissions grant you access to no rows for '
    + 'this query. This is a permissions restriction, not a value of zero. '
    + 'Contact your administrator if you believe you should have access.',
  /**
   * The batcher was invalidated mid-flight (Refresh, persona, profile or model
   * switch). Every enqueued invocation must settle — an unsettled promise is a
   * cell stuck at #GETTING_DATA forever (Bug-6914).
   */
  batcherInvalidated: 'Values are being refreshed. Recalculate when the refresh finishes.',
  invalidDate: 'Excel cannot resolve this date. Use an ISO date such as 2025-01-31.',
  unknownDimension: 'Cannot identify the filter dimension. Check its deployed name.',
  precisionLoss: 'Excel cannot represent this whole number exactly. The rounded value has been withheld.',
  /** The batch request failed with a non-Error throw. */
  batchFailed: 'Batch execution failed. Recalculate or try fewer filters.',
  /** A capped response still omitted one requested scalar after recovery. */
  batchIncomplete:
    'The Tessallite result was incomplete after a bounded retry. Recalculate '
    + 'the cell or reduce the number of distinct filter combinations.',
} as const;

/** The fallback shown when a message cannot be attributed to a known author. */
export const GENERIC_CELL_ERROR =
  'An error occurred. Check the Tessallite panel for details.';

/** True when `message` is one the add-in itself authored. */
export function isSafeCellMessage(message: string): boolean {
  return (Object.values(CELL_MESSAGES) as string[]).includes(message);
}

/** Translate only after the error has passed the exact-message gate. */
const translations = new Map<string, [string, string]>([
  [GENERIC_CELL_ERROR, ['Prüfen Sie die Verbindung in Tessallite und berechnen Sie erneut.', 'Vérifiez la connexion dans Tessallite et relancez le calcul.']],
  [CELL_MESSAGES.noProfile, ['Wählen Sie ein Verbindungsprofil in Tessallite.', 'Choisissez un profil de connexion dans Tessallite.']],
  [CELL_MESSAGES.noModelSelected, ['Wählen Sie ein Projekt und Modell in Tessallite.', 'Choisissez un projet et un modèle dans Tessallite.']],
  [CELL_MESSAGES.recalcUnavailable, ['Berechnung nicht verfügbar. Starten Sie Excel neu.', 'Calcul indisponible. Redémarrez Excel.']],
  [CELL_MESSAGES.contextUnavailable, ['Sitzung nicht lesbar. Öffnen Sie Tessallite erneut und berechnen Sie neu.', 'Session illisible. Rouvrez Tessallite et relancez le calcul.']],
  [CELL_MESSAGES.formulaModelMismatch, ['Wählen Sie in Tessallite das Modell aus der Formel.', 'Sélectionnez dans Tessallite le modèle indiqué dans la formule.']],
  [CELL_MESSAGES.rowSecurity, ['Die Zeilensicherheit blockiert die Abfrage. Lassen Sie die Zugriffsregeln prüfen.', 'La sécurité des lignes bloque la requête. Faites vérifier les règles d’accès.']],
  [CELL_MESSAGES.combination, ['Diese Felder sind nicht kombinierbar. Wählen Sie andere Felder.', 'Ces champs sont incompatibles. Choisissez d’autres champs.']],
  [CELL_MESSAGES.rowSecurityDenyAll, ['Kein Zugriff auf Zeilen. Dies ist kein Nullwert. Fragen Sie die Administration.', 'Aucune ligne autorisée. Ce résultat ne vaut pas zéro. Contactez un administrateur.']],
  [CELL_MESSAGES.kpiEvaluationFailed, ['Prüfen Sie die Kennzahl in Tessallite und berechnen Sie neu.', 'Vérifiez le KPI dans Tessallite et relancez le calcul.']],
  [CELL_MESSAGES.kpiUnavailable, ['Dieser KPI ist im aktuellen veröffentlichten Bereich nicht verfügbar.', 'Ce KPI n’est pas disponible dans le périmètre publié actuel.']],
  [CELL_MESSAGES.batchFailed, ['Berechnung fehlgeschlagen. Versuchen Sie weniger Filter.', 'Échec du calcul. Réduisez les filtres.']],
  [CELL_MESSAGES.batchIncomplete, ['Ergebnis unvollständig. Verwenden Sie weniger Filter.', 'Résultat incomplet. Réduisez les filtres.']],
  [CELL_MESSAGES.badRequest, ['Prüfen Sie die Formelargumente und Filter.', 'Vérifiez les arguments et les filtres de la formule.']],
  [CELL_MESSAGES.listContext, ['Wählen Sie das ursprüngliche Modell, die Persona und die Faktengruppe.', 'Sélectionnez le modèle, la persona et le groupe de faits d’origine.']],
  [CELL_MESSAGES.listSize, ['Listengröße geändert. Prüfen Sie die Vorschau und fügen Sie die Liste erneut ein.', 'La taille de la liste a changé. Vérifiez l’aperçu et réinsérez la liste.']],
  [CELL_MESSAGES.listReferences, ['Mitglieder nicht erkannt. Prüfen Sie Dimension und Listenwerte.', 'Membres non identifiés. Vérifiez la dimension et les valeurs de la liste.']],
  [CELL_MESSAGES.listIncomplete, ['Liste unvollständig. Prüfen Sie die Größe und versuchen Sie es erneut.', 'Liste incomplète. Vérifiez sa taille et réessayez.']],
  [CELL_MESSAGES.sessionExpired, ['Sitzung abgelaufen. Melden Sie sich erneut an.', 'Session expirée. Reconnectez-vous.']],
  [CELL_MESSAGES.notSignedIn, ['Melden Sie sich in Tessallite an.', 'Connectez-vous dans Tessallite.']],
  [CELL_MESSAGES.accessDenied, ['Zugriff verweigert. Prüfen Sie Ihre Persona.', 'Accès refusé. Vérifiez votre persona.']],
  [CELL_MESSAGES.notFound, ['Nicht gefunden. Prüfen Sie das Modell.', 'Élément introuvable. Vérifiez le modèle.']],
  [CELL_MESSAGES.publishedModelUnavailable, ['Das Modell muss erneut bereitgestellt werden.', 'Demandez un nouveau déploiement du modèle.']],
  [CELL_MESSAGES.requestTimedOut, ['Zeitüberschreitung. Prüfen Sie die Verbindung.', 'Délai dépassé. Vérifiez la connexion.']],
  [CELL_MESSAGES.tooLarge, ['Anfrage zu groß. Schränken Sie die Filter ein.', 'Demande trop volumineuse. Affinez les filtres.']],
  [CELL_MESSAGES.rateLimited, ['Zu viele Anfragen. Warten Sie kurz und berechnen Sie neu.', 'Trop de demandes. Patientez puis relancez le calcul.']],
  [CELL_MESSAGES.serverError, ['Serverfehler. Versuchen Sie es später erneut.', 'Erreur du serveur. Réessayez plus tard.']],
  [CELL_MESSAGES.sourceError, ['Die Quelle konnte nicht antworten. Prüfen Sie die Filter.', 'La source ne peut pas répondre. Vérifiez les filtres.']],
  [CELL_MESSAGES.unavailable, ['Dienst vorübergehend nicht verfügbar. Versuchen Sie es später erneut.', 'Service temporairement indisponible. Réessayez plus tard.']],
  [CELL_MESSAGES.dateRequired, ['Fügen Sie für diese Kennzahl ein Jahr oder einen Monat hinzu.', 'Ajoutez une année ou un mois pour cette mesure.']],
  [CELL_MESSAGES.unknownField, ['Prüfen Sie die Modell- und Feldnamen.', 'Vérifiez les noms du modèle et du champ.']],
  [CELL_MESSAGES.invalid, ['Ungültige Abfrage. Prüfen Sie Felder und Filter.', 'Requête incorrecte. Vérifiez les champs et les filtres.']],
  [CELL_MESSAGES.requestFailed, ['Anfrage fehlgeschlagen. Prüfen Sie Tessallite.', 'Échec de la demande. Vérifiez le volet Tessallite.']],
  [CELL_MESSAGES.invalidDate, ['Excel erkennt das Datum nicht. Verwenden Sie ein ISO-Datum wie 2025-01-31.', 'Date inconnue pour Excel. Utilisez une date ISO comme 2025-01-31.']],
  [CELL_MESSAGES.unknownDimension, ['Prüfen Sie den veröffentlichten Namen der Filterdimension.', 'Vérifiez le nom déployé de la dimension du filtre.']],
  [CELL_MESSAGES.precisionLoss, ['Excel kann diese ganze Zahl nicht exakt darstellen. Der gerundete Wert wurde ausgeblendet.', 'Excel ne peut pas représenter exactement cet entier. La valeur arrondie est masquée.']],
  [CELL_MESSAGES.batcherInvalidated, ['Werte werden aktualisiert. Berechnen Sie danach neu.', 'Actualisation en cours. Relancez le calcul ensuite.']],
]);

function cellLanguage() {
  const office = typeof Office !== 'undefined' ? Office.context : undefined;
  const locale = office?.displayLanguage || office?.contentLanguage ||
    (typeof navigator !== 'undefined' ? navigator.language : '');
  return locale?.toLowerCase().split(/[-_]/)[0];
}

function cellText(en: string, de: string, fr: string): string {
  const language = cellLanguage();
  return language === 'de' ? de : language === 'fr' ? fr : en;
}

export function localizeCellMessage(message: string): string {
  const translated = translations.get(message);
  if (!translated) return message;
  return cellText(message, ...translated);
}

export function previewWarning(warning: string): string {
  switch (previewReason(warning)) {
    case 'forbidden': return localizeCellMessage(CELL_MESSAGES.accessDenied);
    case 'references': return localizeCellMessage(CELL_MESSAGES.listReferences);
    case 'truncated': return localizeCellMessage(CELL_MESSAGES.listIncomplete);
    case 'busy': return localizeCellMessage(CELL_MESSAGES.unavailable);
    case 'denied': return localizeCellMessage(CELL_MESSAGES.rowSecurityDenyAll);
    case 'missing': return localizeCellMessage(CELL_MESSAGES.notFound);
    case 'advanced': return cellText(
      'Preview is unavailable for advanced MDX. Use an XMLA connection.',
      'Für erweitertes MDX ist keine Vorschau möglich. Verwenden Sie eine XMLA-Verbindung.',
      'Aperçu indisponible pour le MDX avancé. Utilisez une connexion XMLA.');
    default: return cellText(
      'List membership could not be verified. Ask a modeller to check the list definition.',
      'Liste nicht überprüfbar. Lassen Sie die Definition prüfen.',
      'Liste invérifiable. Faites vérifier sa définition.');
  }
}

export function listWarningMessage(warnings: string[]): string {
  return [...new Set(warnings.map(previewWarning))].join(' ');
}

export function listLimitMessage(total: number, loaded: number, sqlMembership = false): string {
  if (!Number.isSafeInteger(total) || total < loaded) return previewWarning('');
  if (sqlMembership) {
    return cellText(
      `The named list has ${total} members. LISTBYID could only retrieve ${loaded} because of the preview limit. Narrow the list definition.`,
      `Die benannte Liste enthält ${total} Elemente. LISTBYID konnte wegen des Vorschau-Limits nur ${loaded} abrufen. Schränken Sie die Listendefinition ein.`,
      `La liste nommée contient ${total} membres. LISTBYID n’a pu récupérer que ${loaded} en raison de la limite d’aperçu. Affinez la définition de la liste.`);
  }
  return cellText(
    `The named list has ${total} members. LISTBYID could only retrieve ${loaded} because of the preview limit. Use CUBESET.`,
    `Die Vorschau enthält nur ${loaded} von ${total} Elementen. Verwenden Sie CUBESET.`,
    `L’aperçu contient seulement ${loaded} membres sur ${total}. Utilisez CUBESET.`);
}

export function missingKpiProperty(property: 'value' | 'goal' | 'status' | 'trend', name?: string) {
  const kpi = name ? `KPI "${name}"` : 'KPI';
  return cellText(
    `${kpi} ${property} is not available. Check the KPI in Tessallite.`,
    `${kpi}: ${property} nicht verfügbar. Prüfen Sie den KPI in Tessallite.`,
    `${kpi} : ${property} indisponible. Vérifiez le KPI dans Tessallite.`);
}

export const formulaText = {
  model: () => cellText(
    'Model name is required.',
    'Geben Sie den Modellnamen ein.',
    'Indiquez le nom du modèle.'),
  measure: () => cellText(
    'Measure name is required.',
    'Geben Sie den Kennzahlnamen ein.',
    'Indiquez le nom de la mesure.'),
  filter: () => cellText(
    'Each filter requires a dimension name and a non-empty value.',
    'Geben Sie für jeden Filter Dimension und Wert ein.',
    'Indiquez une dimension et une valeur pour chaque filtre.'),
  listFilter: () => cellText(
    'Each filter requires a dimension name and a member value.',
    'Geben Sie für jeden Filter einen Dimensionsnamen und einen Mitgliedswert ein.',
    'Chaque filtre requiert un nom de dimension et une valeur de membre.'),
  measureEmpty: (measure: string) => cellText(
    `No data for measure "${measure}".`,
    `Keine Daten für „${measure}“. Prüfen Sie die Filter.`,
    `Aucune donnée pour « ${measure} ». Vérifiez les filtres.`),
  kpi: () => cellText(
    'KPI name is required.',
    'Geben Sie den KPI-Namen ein.',
    'Indiquez le nom du KPI.'),
  property: () => cellText(
    'Property is required (value, goal, status, or trend).',
    'Geben Sie value, goal, status oder trend ein.',
    'Indiquez value, goal, status ou trend.'),
  invalidProperty: () => cellText(
    'Invalid property. Use "value", "goal", "status", or "trend".',
    'Ungültige Eigenschaft. Verwenden Sie value, goal, status oder trend.',
    'Propriété incorrecte. Utilisez value, goal, status ou trend.'),
  unknownKpi: (kpiName: string) => cellText(
    `Unknown KPI "${kpiName}". Check the KPI name in the Tessallite panel.`,
    `Unbekannter KPI „${kpiName}“. Prüfen Sie den Namen in Tessallite.`,
    `KPI inconnu « ${kpiName} ». Vérifiez le nom dans Tessallite.`),
  ambiguousKpi: (kpiName: string) => cellText(
    `Ambiguous KPI "${kpiName}". Re-insert the KPI from the Tessallite panel using its unique technical name.`,
    `Mehrdeutiger KPI „${kpiName}“. Fügen Sie den KPI aus Tessallite mit seinem eindeutigen technischen Namen erneut ein.`,
    `KPI ambigu « ${kpiName} ». Réinsérez le KPI depuis Tessallite avec son nom technique unique.`),
  kpiNameClash: (kpiName: string) => cellText(
    `"${kpiName}" is the technical name of one KPI and the display name of another. Ask a modeller to rename one of them.`,
    `„${kpiName}“ ist der technische Name eines KPI und der Anzeigename eines anderen. Lassen Sie einen davon im Modell umbenennen.`,
    `« ${kpiName} » est le nom technique d’un KPI et le nom affiché d’un autre. Demandez à un modélisateur de renommer l’un des deux.`),
  dimension: () => cellText(
    'Dimension name is required.',
    'Geben Sie den Dimensionsnamen ein.',
    'Indiquez le nom de la dimension.'),
  member: () => cellText(
    'Member value is required. Use text, a number, a date or empty text with Match NULL set to TRUE.',
    'Geben Sie Text, eine Zahl, ein Datum oder leeren Text mit Match NULL = TRUE ein.',
    'Indiquez un texte, un nombre, une date ou un texte vide avec Match NULL à TRUE.'),
  listMember: () => cellText(
    'Member value is required.',
    'Geben Sie einen Mitgliedswert ein.',
    'Indiquez une valeur de membre.'),
  memberEmpty: (measure: string, dimension: string, member: string | number | null) => {
    const selection = member === null ? `${dimension} IS NULL` : `${dimension}="${member}"`;
    return cellText(
      `No data for "${measure}" where ${selection}.`,
      `Keine Daten für „${measure}“ bei ${selection}. Prüfen Sie die Filter.`,
      `Aucune donnée pour « ${measure} » avec ${selection}. Vérifiez les filtres.`);
  },
};
