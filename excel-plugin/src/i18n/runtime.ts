type StringTree = { readonly [key: string]: string | StringTree };

// The task pane has no RTL theme/Arabic catalogue yet. Keep this allow-list
// empty until both are shipped together; setting `dir=rtl` on the existing
// LTR MUI controls mirrors the pane while leaving English copy in place and
// can move actions off the narrow Office task-pane viewport (Bug-9211).
const RTL_LOCALES = new Set<string>();
let activeLocale = "en";

const taskPaneTranslations: Record<string, Record<string, string>> = {
  de: {
    "filter.equals": "Gleich",
    "filter.notEquals": "Ungleich",
    "filter.contains": "Enthält",
    "filter.notContains": "Enthält nicht",
    "filter.greaterThan": "Größer als",
    "filter.lessThan": "Kleiner als",
    "filter.dateRange": "Datumsbereich",
    "filter.inSet": "In Menge",
    "kpiCard.insertTrend": "Trend einfügen",
    "kpiCard.insertTrendDesc": "Numerischer Trendcode (1 Verbesserung, 0 stabil, -1 Verschlechterung)",
    "kpiCard.evaluationFailed": "KPI-Auswertung fehlgeschlagen.",
    "kpiCard.unavailable": "Dieser KPI ist im aktuellen veröffentlichten Bereich nicht verfügbar.",
    "fieldCard.previewMembers": "Elementvorschau",
    "fieldCard.previewMembersAria": "Vorschau der Elemente von {{name}}",
    "fieldCard.addToRows": "Zu Zeilen hinzufügen",
    "fieldCard.addToRowsAria": "{{name}} zu Zeilen hinzufügen",
    "fieldCard.detailsAria": "{{action}} für {{name}}",
    "measureCard.showDetails": "Details anzeigen",
    "measureCard.hideDetails": "Details ausblenden",
    "namedSetLibrary.fixed": "Fest",
    "namedSetLibrary.dynamic": "Dynamisch",
    "namedSetLibrary.filtered": "Gefiltert",
    "namedSetLibrary.mdx": "MDX",
    "namedSetLibrary.list": "Liste",
    "namedSetLibrary.members": "Elemente aus {{dim}} ({{count}})",
    "namedSetLibrary.top": "Oberste {{count}} {{entity}} nach {{measure}}",
    "namedSetLibrary.bottom": "Unterste {{count}} {{entity}} nach {{measure}}",
    "namedSetLibrary.conditions": "{{entity}} mit {{count}} Bedingungen",
    "measureCard.detailDescription": "Beschreibung",
    "measureCard.detailDefinition": "Definition",
    "measureCard.detailFolder": "Ordner",
    "kpiCard.detailStatus": "Status",
    "kpiCard.chipCertified": "Zertifiziert",
    "kpiCard.chipDeprecated": "Veraltet",
    "connection.functionsUnbound": "Formeln sind eventuell inaktiv. Fügen Sie das Add-In über Einfügen > Meine Add-Ins > Freigegebener Ordner erneut ein oder starten Sie Excel neu.",
    "errors.badRequest": "Ungültige Anfrage. Prüfen Sie Felder und Filter.",
    "errors.timeout": "Zeitüberschreitung. Schränken Sie die Filter ein und versuchen Sie es erneut.",
    "errors.session": "Sitzung abgelaufen. Melden Sie sich erneut an.",
    "errors.denied": "Zugriff verweigert. Prüfen Sie Ihre Persona oder fragen Sie die Administration.",
    "errors.missing": "Ressource nicht gefunden. Prüfen Sie das Modell und seine veröffentlichten Felder.",
    "errors.deploy": "Die veröffentlichte Modellversion ist nicht verfügbar. Bitten Sie um eine erneute Bereitstellung und aktualisieren Sie dann die Daten.",
    "errors.large": "Anfrage zu groß. Wählen Sie weniger Felder oder engere Filter.",
    "errors.invalid": "Ungültige Abfrage. Prüfen Sie Felder, Filterwerte und Operatoren.",
    "errors.limit": "Zu viele Anfragen. Warten Sie kurz und versuchen Sie es erneut.",
    "errors.source": "Die Quelle konnte die Abfrage nicht verarbeiten. Prüfen Sie Felder und Filter.",
    "errors.busy": "Dienst vorübergehend nicht verfügbar. Versuchen Sie es später erneut.",
    "errors.server": "Serverfehler. Versuchen Sie es später erneut oder kontaktieren Sie den Support.",
    "errors.failed": "Anfrage fehlgeschlagen. Prüfen Sie Ihre Auswahl und versuchen Sie es erneut.",
    "errors.rebuild": "Die gespeicherte Abfrage passt nicht mehr zum Modell. Prüfen Sie die veröffentlichten Felder und erstellen Sie die Tabelle neu.",
    "errors.rowSecurity": "Die Zeilensicherheit blockiert diese Abfrage. Lassen Sie die Zugriffsregeln prüfen.",
    "errors.timeComparison": "Ein Zeitvergleich hat keine eindeutigen Detailzeilen. Verwenden Sie die Basiskennzahl.",
    "errors.repeatedRows": "Diese Abfrage würde Zeilen wiederholen. Lassen Sie die Dimensionen prüfen.",
    "errors.drillDefinition": "Die Detailspalten lassen sich nicht kombinieren. Lassen Sie die Spalten und Verknüpfungen prüfen.",
    "errors.noColumns": "Sie dürfen keine Detailspalten sehen. Bitten Sie um Zugriff.",
    "errors.hierarchy": "Diese Hierarchie lässt sich hier nicht erweitern. Wählen Sie einen anderen Pfad oder Detailzeilen.",
    "errors.stale": "Das Ergebnis hat sich geändert. Starten Sie die Detailabfrage neu.",
    "errors.combination": "Diese Felder lassen sich nicht kombinieren. Wählen Sie andere Felder.",
    "toasts.sheetProtected": "Dieses Blatt ist geschützt. Heben Sie den Schutz auf oder wählen Sie ein anderes Blatt.",
    "namedSetLibrary.loadingPreview": "Vorschau wird geladen...",
    "namedSetLibrary.more": "...und {{count}} weitere",
    "namedSetLibrary.truncated": "Nur ein Teil der Liste wurde zurückgegeben.",
    "namedSetLibrary.rows": "Als Zeilen einfügen",
    "namedSetLibrary.columns": "Als Spalten einfügen",
    "namedSetLibrary.filter": "Als Filter einfügen",
    "namedSetLibrary.cubeSet": "Als CUBESET einfügen",
    "namedSetLibrary.previewEmpty": "Keine Vorschau verfügbar.",
    "namedSetLibrary.previewFailed": "Die Liste konnte nicht geladen werden. Prüfen Sie die Verbindung.",
    "namedSetLibrary.previewMissing": "Liste nicht gefunden. Prüfen Sie Ihre Persona und ob die Liste veröffentlicht ist.",
    "namedSetLibrary.previewAdvanced": "Für erweitertes MDX ist keine Vorschau möglich. Verwenden Sie eine XMLA-Verbindung.",
    "namedSetLibrary.previewIncomplete": "Liste nicht überprüfbar. Lassen Sie die Definition prüfen.",
    "namedSetLibrary.previewDenied": "Die Zeilensicherheit sperrt alle Mitglieder. Lassen Sie Ihre Berechtigungen prüfen.",
    "common.search": "Suchen...",
    "common.clearSearch": "Suche löschen",
    "common.close": "Schließen",
    "profileSwitcher.remove": "Entfernen",
    "reportBuilder.modelSelectorAria": "Modellauswahl",
    "reportBuilder.modelLabel": "Modell",
    "persona.default": "Standard",
    "drill.snapshot": "Diese Tabelle ist eine Momentaufnahme. Rufen Sie die Details der ursprünglichen Zelle erneut ab.",
    "drill.insertSheet": "Geladene Zeilen ab aktiver Zelle einfügen",
    "trace.unknownRoute": "Anderer Abfrageweg",
    "common.membersTruncated": "Es wird nur ein Teil der Mitgliederliste angezeigt.",
    "status.connected": "Verbunden",
    "status.disconnected": "Getrennt",
    "status.reconnecting": "Verbindung wird wiederhergestellt",
    "status.loading": "Wird geladen...",
    "app.askTessallite": "Tessallite fragen",
    "app.selectedValue": "Ausgewählter Wert",
    "app.drillThrough": "Drillthrough",
    "app.drillThroughCell": "Drillthrough für ausgewählte Zelle",
    "app.sectionsAria": "Tessallite-Taskpane-Bereiche",
    "app.projectSelectorAria": "Projektauswahl",
    "app.glossary": "Glossar",
    "app.glossaryAria": "Glossar öffnen",
    "app.settings": "Einstellungen",
    "app.settingsAria": "Einstellungen öffnen",
    "app.diagnosticsMenuItem": "Diagnose",
    "app.signOut": "Abmelden",
    "app.projectLabel": "Projekt",
    "app.tabAnalyse": "Analysieren",
    "app.tabKpis": "KPIs",
    "app.retry": "Erneut versuchen",
    "app.viewingAs": "Ansicht als",
    "app.resetToDefault": "Auf Standard zurücksetzen",
    "app.chatMessagesAria": "Chatnachrichten",
    "app.reportBuilderAria": "Berichtsgenerator",
    "app.kpiScorecardAria": "KPI-Scorecard",
    "app.profileRemoved": "Profil entfernt",
    "projects.none": "Keine Projekte verfügbar. Erstellen Sie eines in der Tessallite-Webanwendung.",
    "projects.noModels": "Keine Modelle für das ausgewählte Projekt verfügbar.",
    "projects.loadFailed": "Projekte konnten nicht geladen werden",
    "projects.noneSelected": "Kein Projekt ausgewählt. Fügen Sie ein Projekt in der Tessallite-Webanwendung hinzu.",
    "auth.signingOut": "Die Sitzung wird beendet und die Arbeitsmappe aktualisiert…",
    "auth.cleanupFailed": "Die Abmeldung ist unvollständig. Diese Arbeitsmappe kann noch frühere Ergebnisse anzeigen. Versuchen Sie es erneut.",
    "auth.loginFailed": "Anmeldung fehlgeschlagen",
    "connection.restored": "Verbindung wiederhergestellt",
    "connection.lost": "Verbindung verloren. Prüfe erneut alle 30 Sekunden.",
    "chatShell.newConversation": "Neue Unterhaltung",
    "chatShell.conversationHistory": "Unterhaltungsverlauf",
    "chatShell.deleteTitle": "Unterhaltung löschen",
    "chatShell.deleteConfirmation": "Diese Aktion kann nicht rückgängig gemacht werden. Unterhaltung löschen?",
    "chatShell.cancel": "Abbrechen",
    "chatShell.delete": "Löschen",
    "chatShell.unavailableTitle": "Konversationsanalyse nicht verfügbar",
    "chatShell.unavailableDescription": "Bitten Sie Ihren Tessallite-Administrator, einen LLM-Anbieter zu konfigurieren.",
    "chatShell.composerPlaceholder": "Stellen Sie eine Frage zu Ihren Daten...",
    "errorBoundary.title": "Etwas ist schiefgelaufen",
    "errorBoundary.description": "Im Plugin ist ein unerwarteter Fehler aufgetreten. Schließen und öffnen Sie den Taskbereich erneut.",
    "errorBoundary.persistNote": "Wenn das Problem weiterhin besteht, wenden Sie sich an Ihren Tessallite-Administrator.",
  },
  fr: {
    "filter.equals": "Égal à",
    "filter.notEquals": "Différent de",
    "filter.contains": "Contient",
    "filter.notContains": "Ne contient pas",
    "filter.greaterThan": "Supérieur à",
    "filter.lessThan": "Inférieur à",
    "filter.dateRange": "Plage de dates",
    "filter.inSet": "Dans la liste",
    "kpiCard.insertTrend": "Insérer la tendance",
    "kpiCard.insertTrendDesc": "Code numérique de tendance (1 amélioration, 0 stable, -1 détérioration)",
    "kpiCard.evaluationFailed": "Échec de l’évaluation du KPI.",
    "kpiCard.unavailable": "Ce KPI n’est pas disponible dans le périmètre publié actuel.",
    "fieldCard.previewMembers": "Aperçu des membres",
    "fieldCard.previewMembersAria": "Aperçu des membres de {{name}}",
    "fieldCard.addToRows": "Ajouter aux lignes",
    "fieldCard.addToRowsAria": "Ajouter {{name}} aux lignes",
    "fieldCard.detailsAria": "{{action}} pour {{name}}",
    "measureCard.showDetails": "Afficher les détails",
    "measureCard.hideDetails": "Masquer les détails",
    "namedSetLibrary.fixed": "Fixe",
    "namedSetLibrary.dynamic": "Dynamique",
    "namedSetLibrary.filtered": "Filtrée",
    "namedSetLibrary.mdx": "MDX",
    "namedSetLibrary.list": "Liste",
    "namedSetLibrary.members": "Membres de {{dim}} ({{count}})",
    "namedSetLibrary.top": "Les {{count}} premiers {{entity}} par {{measure}}",
    "namedSetLibrary.bottom": "Les {{count}} derniers {{entity}} par {{measure}}",
    "namedSetLibrary.conditions": "{{entity}} correspondant à {{count}} conditions",
    "measureCard.detailDescription": "Description",
    "measureCard.detailDefinition": "Définition",
    "measureCard.detailFolder": "Dossier",
    "kpiCard.detailStatus": "Statut",
    "kpiCard.chipCertified": "Certifié",
    "kpiCard.chipDeprecated": "Obsolète",
    "connection.functionsUnbound": "Les formules sont peut-être inactives. Réinsérez le complément via Insertion > Mes compléments > Dossier partagé ou redémarrez Excel.",
    "errors.badRequest": "Demande incorrecte. Vérifiez les champs et les filtres.",
    "errors.timeout": "Délai dépassé. Affinez les filtres et réessayez.",
    "errors.session": "Session expirée. Reconnectez-vous.",
    "errors.denied": "Accès refusé. Vérifiez votre persona ou contactez un administrateur.",
    "errors.missing": "Ressource introuvable. Vérifiez le modèle et ses champs publiés.",
    "errors.deploy": "La version publiée est indisponible. Demandez un nouveau déploiement du modèle puis actualisez.",
    "errors.large": "Demande trop volumineuse. Réduisez les champs ou affinez les filtres.",
    "errors.invalid": "Requête incorrecte. Vérifiez les champs, valeurs et opérateurs de filtre.",
    "errors.limit": "Trop de demandes. Patientez puis réessayez.",
    "errors.source": "La source ne peut pas traiter la requête. Vérifiez les champs et les filtres.",
    "errors.busy": "Service temporairement indisponible. Réessayez plus tard.",
    "errors.server": "Erreur du serveur. Réessayez plus tard ou contactez le support.",
    "errors.failed": "Échec de la demande. Vérifiez la sélection et réessayez.",
    "errors.rebuild": "La requête enregistrée ne correspond plus au modèle. Vérifiez les champs publiés et recréez le tableau.",
    "errors.rowSecurity": "La sécurité des lignes bloque cette requête. Demandez une vérification des règles d’accès.",
    "errors.timeComparison": "Une comparaison temporelle ne correspond pas à un seul ensemble de lignes. Utilisez la mesure de base.",
    "errors.repeatedRows": "Cette requête répéterait des lignes. Faites vérifier les dimensions.",
    "errors.drillDefinition": "Ces colonnes de détail sont incompatibles. Faites vérifier les colonnes et les jointures.",
    "errors.noColumns": "Vous ne pouvez voir aucune colonne de détail. Demandez un accès.",
    "errors.hierarchy": "Cette hiérarchie ne peut pas être développée ici. Choisissez un autre chemin ou les lignes de détail.",
    "errors.stale": "Le résultat a changé. Relancez la consultation du détail.",
    "errors.combination": "Ces champs ne peuvent pas être combinés. Choisissez d’autres champs.",
    "toasts.sheetProtected": "Cette feuille est protégée. Retirez la protection ou choisissez une autre feuille.",
    "namedSetLibrary.loadingPreview": "Chargement de l’aperçu...",
    "namedSetLibrary.more": "...et {{count}} de plus",
    "namedSetLibrary.truncated": "Seule une partie de la liste a été renvoyée.",
    "namedSetLibrary.rows": "Insérer en lignes",
    "namedSetLibrary.columns": "Insérer en colonnes",
    "namedSetLibrary.filter": "Insérer comme filtre",
    "namedSetLibrary.cubeSet": "Insérer comme CUBESET",
    "namedSetLibrary.previewEmpty": "Aucun aperçu disponible.",
    "namedSetLibrary.previewFailed": "Impossible de charger la liste. Vérifiez la connexion.",
    "namedSetLibrary.previewMissing": "Liste introuvable. Vérifiez votre persona et la publication de la liste.",
    "namedSetLibrary.previewAdvanced": "Aperçu indisponible pour le MDX avancé. Utilisez une connexion XMLA.",
    "namedSetLibrary.previewIncomplete": "Liste invérifiable. Faites vérifier sa définition.",
    "namedSetLibrary.previewDenied": "La sécurité des lignes bloque tous les membres. Faites vérifier vos droits.",
    "common.search": "Rechercher...",
    "common.clearSearch": "Effacer la recherche",
    "common.close": "Fermer",
    "profileSwitcher.remove": "Supprimer",
    "reportBuilder.modelSelectorAria": "Sélection du modèle",
    "reportBuilder.modelLabel": "Modèle",
    "persona.default": "Par défaut",
    "drill.snapshot": "Ce tableau est un instantané. Consultez à nouveau le détail de la cellule d’origine.",
    "drill.insertSheet": "Insérer les lignes chargées à partir de la cellule active",
    "trace.unknownRoute": "Autre chemin",
    "common.membersTruncated": "Seule une partie de la liste des membres est affichée.",
    "status.connected": "Connecté",
    "status.disconnected": "Déconnecté",
    "status.reconnecting": "Reconnexion",
    "status.loading": "Chargement...",
    "app.askTessallite": "Demander à Tessallite",
    "app.selectedValue": "Valeur sélectionnée",
    "app.drillThrough": "Voir le détail",
    "app.drillThroughCell": "Voir le détail de la cellule sélectionnée",
    "app.sectionsAria": "Sections du volet Tessallite",
    "app.projectSelectorAria": "Sélecteur de projet",
    "app.glossary": "Glossaire",
    "app.glossaryAria": "Ouvrir le glossaire",
    "app.settings": "Paramètres",
    "app.settingsAria": "Ouvrir les paramètres",
    "app.diagnosticsMenuItem": "Diagnostics",
    "app.signOut": "Se déconnecter",
    "app.projectLabel": "Projet",
    "app.tabAnalyse": "Analyser",
    "app.tabKpis": "KPIs",
    "app.retry": "Réessayer",
    "app.viewingAs": "Vue en tant que",
    "app.resetToDefault": "Rétablir la valeur par défaut",
    "app.chatMessagesAria": "Messages du chat",
    "app.reportBuilderAria": "Générateur de rapports",
    "app.kpiScorecardAria": "Tableau de bord KPI",
    "app.profileRemoved": "Profil supprimé",
    "projects.none": "Aucun projet disponible. Créez-en un dans l'application web Tessallite.",
    "projects.noModels": "Aucun modèle disponible pour le projet sélectionné.",
    "projects.loadFailed": "Impossible de charger les projets",
    "projects.noneSelected": "Aucun projet sélectionné. Ajoutez un projet dans l'application web Tessallite.",
    "auth.signingOut": "Fermeture de la session et actualisation du classeur…",
    "auth.cleanupFailed": "La déconnexion est incomplète. Ce classeur peut encore afficher les résultats précédents. Réessayez pour terminer la déconnexion.",
    "auth.loginFailed": "Échec de la connexion",
    "connection.restored": "Connexion rétablie",
    "connection.lost": "Connexion perdue. Nouvelle vérification toutes les 30 secondes.",
    "chatShell.newConversation": "Nouvelle conversation",
    "chatShell.conversationHistory": "Historique des conversations",
    "chatShell.deleteTitle": "Supprimer la conversation",
    "chatShell.deleteConfirmation": "Cette action est irréversible. Supprimer cette conversation ?",
    "chatShell.cancel": "Annuler",
    "chatShell.delete": "Supprimer",
    "chatShell.unavailableTitle": "Analyse conversationnelle indisponible",
    "chatShell.unavailableDescription": "Contactez votre administrateur Tessallite pour configurer un fournisseur LLM.",
    "chatShell.composerPlaceholder": "Posez une question sur vos données...",
    "errorBoundary.title": "Un problème est survenu",
    "errorBoundary.description": "Le plugin a rencontré une erreur inattendue. Fermez puis rouvrez le volet de tâches.",
    "errorBoundary.persistNote": "Si le problème persiste, contactez votre administrateur Tessallite.",
  },
};

const chatTranslations: Record<string, Record<string, string>> = {
  de: {
    "route.aggregate": "Aggregat",
    "route.pocket": "Pocket-Tabelle",
    "route.named_query": "Benannte Abfrage",
    "route.source": "Live-Quelle",
    "route.composite": "Kombinierte Modelle",
    "chat.chatAria": "Chat",
    "chat.emptyHint": "Stellen Sie eine Frage, um zu beginnen.",
    "chat.emptyTitle": "Noch keine Nachrichten",
    "chat.requestError": "Etwas ist schiefgelaufen. Bitte versuchen Sie es erneut.",
    "chat.retry": "Erneut versuchen",
    "chat.thinking": "Denkt nach...",
    "composer.placeholder": "Stellen Sie eine Frage zu Ihren Daten...",
    "composer.messageInputAria": "Nachrichteneingabe",
    "composer.sendAria": "Nachricht senden",
    "turn.errorFallback": "Beim Erstellen dieser Antwort ist ein Fehler aufgetreten.",
    "turn.refused": "Diese Anfrage wurde abgelehnt",
    "badges.rows": "{{displayCount}} Zeilen",
    "badges.rows.one": "{{displayCount}} Zeile",
    "turn.showData.one": "Daten anzeigen ({{count}} Zeile)",
    "turn.showData": "Daten anzeigen ({{count}} Zeilen)",
    "modelPicker.projectDefaultHint": "Wählt aus den für Sie verfügbaren Modellen",
    "badges.seconds": "{{seconds}} s",
    "chart.truncated": "Zeige die ersten {{count}} von {{total}} Zeilen",
    "steps.header": "Schritte ({{n}})",
    "steps.step": "Schritt {{n}}",
    // R2-B04: these keys were added to chatStrings.ts's English fallback
    // only, not here, despite the L0 commit claiming "en + de/fr" — an
    // external cross-family review caught the gap. Translations match
    // tessallite/frontend's de locale for the same keys.
    "chart.measuresDimension": "Kennzahlen",
    "chart.rowLabel": "Zeile {{n}}",
    "chart.rowsDimension": "Zeilen",
    "chart.valueSeriesName": "Wert",
    "chat.scrollToBottomAria": "Nach unten scrollen",
  },
  fr: {
    "route.aggregate": "Agrégat",
    "route.pocket": "Table Pocket",
    "route.named_query": "Requête nommée",
    "route.source": "Source en direct",
    "route.composite": "Modèles combinés",
    "chat.chatAria": "Chat",
    "chat.emptyHint": "Posez une question pour commencer.",
    "chat.emptyTitle": "Aucun message pour le moment",
    "chat.requestError": "Un problème est survenu. Réessayez.",
    "chat.retry": "Réessayer",
    "chat.thinking": "Réflexion...",
    "composer.placeholder": "Posez une question sur vos données...",
    "composer.messageInputAria": "Saisie du message",
    "composer.sendAria": "Envoyer le message",
    "turn.errorFallback": "Une erreur est survenue pendant la génération de cette réponse.",
    "turn.refused": "Cette demande a été refusée",
    "badges.rows": "{{displayCount}} lignes",
    "badges.rows.one": "{{displayCount}} ligne",
    "turn.showData.one": "Afficher les données ({{count}} ligne)",
    "turn.showData": "Afficher les données ({{count}} lignes)",
    "modelPicker.projectDefaultHint": "Choisit parmi les modèles auxquels vous avez accès",
    "badges.seconds": "{{seconds}} s",
    "chart.truncated": "Affichage des {{count}} premières lignes sur {{total}}",
    "steps.header": "Étapes ({{n}})",
    "steps.step": "Étape {{n}}",
    // R2-B04: see the matching comment in the `de` block above.
    "chart.measuresDimension": "Mesures",
    "chart.rowLabel": "Ligne {{n}}",
    "chart.rowsDimension": "Lignes",
    "chart.valueSeriesName": "Valeur",
    "chat.scrollToBottomAria": "Défiler vers le bas",
  },
};

export function normaliseLocale(locale?: string | null): string {
  const base = (locale || "en").toLowerCase().split(/[-_]/)[0];
  return base || "en";
}

export function setActiveLocale(locale?: string | null): string {
  activeLocale = normaliseLocale(locale);
  if (typeof document !== "undefined") {
    document.documentElement.lang = activeLocale;
    document.documentElement.dir = RTL_LOCALES.has(activeLocale) ? "rtl" : "ltr";
  }
  return activeLocale;
}

export function getActiveLocale(): string {
  return activeLocale;
}

export function initialiseLocale(): string {
  const officeLocale = typeof Office !== "undefined"
    ? Office.context?.displayLanguage || Office.context?.contentLanguage
    : undefined;
  const browserLocale = typeof navigator !== "undefined" ? navigator.language : undefined;
  return setActiveLocale(officeLocale || browserLocale || "en");
}

export function interpolate(template: string, params?: Record<string, string | number>): string {
  if (!params) return template;
  let rendered = template;
  for (const [key, value] of Object.entries(params)) {
    rendered = rendered.split(`{{${key}}}`).join(String(value));
  }
  return rendered;
}

function flatten(tree: StringTree, prefix = "", out: Record<string, string> = {}): Record<string, string> {
  for (const [key, value] of Object.entries(tree)) {
    const fullKey = prefix ? `${prefix}.${key}` : key;
    if (typeof value === "string") out[fullKey] = value;
    else flatten(value, fullKey, out);
  }
  return out;
}

function valueAt(tree: StringTree, path: string[]): string | StringTree {
  let current: string | StringTree = tree;
  for (const segment of path) {
    if (typeof current === "string") return current;
    current = current[segment] as string | StringTree;
  }
  return current;
}

export function localizeObject<T extends StringTree>(english: T): T {
  const englishFlat = flatten(english);
  const wrap = (path: string[]): StringTree =>
    new Proxy({} as StringTree, {
      get(_target, prop) {
        if (typeof prop !== "string") return undefined;
        const nextPath = [...path, prop];
        const englishValue = valueAt(english, nextPath);
        if (typeof englishValue === "string") {
          const key = nextPath.join(".");
          return taskPaneTranslations[activeLocale]?.[key] ?? englishFlat[key] ?? englishValue;
        }
        return wrap(nextPath);
      },
    });
  return wrap([]) as T;
}

/** The language that supplies the chat text: the active one, or English when it has no catalogue. */
export function chatCatalogueLocale(): string {
  return chatTranslations[activeLocale] ? activeLocale : "en";
}

export function translateChat(
  key: string,
  english: string,
  params?: Record<string, string | number>,
): string {
  const template = chatTranslations[activeLocale]?.[key] ?? english;
  return interpolate(template, params);
}
