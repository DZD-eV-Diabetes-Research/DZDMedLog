import type {
    SchemaAdministeredByDoctorAnswers,
    SchemaConsumedMedsTodayAnswers,
    SchemaDenialReason,
    SchemaEventTypeMode,
    SchemaGrantScope,
    SchemaIntakeDatePrecision,
    SchemaIntakeEndDateOption,
    SchemaIntakeRegularOrAsNeededAnswers,
    SchemaIntakeStartDateOption,
    SchemaIntervalOfDailyDoseAnswers,
    SchemaProbandExternalIdNormalization,
    SchemaSourceOfDrugInformationAnwers
} from "#open-fetch-schemas/medlogapi";

export const drugSourceOptions: { value: SchemaSourceOfDrugInformationAnwers; label: string }[] = [
    { value: "Study participant: verbal specification", label: "Probandenangabe" },
    { value: "Medication package: Scanned PZN", label: "Medikamentenpackung: PZN gescannt" },
    { value: "Medication package: Typed in PZN", label: "Medikamentenpackung: PZN getippt" },
    { value: "Medication package: Drug name", label: "Medikamentenpackung: Arzneimittelname" },
    { value: "Medication leaflet", label: "Beipackzettel" },
    { value: "Study participant: medication plan", label: "Medikamentenplan" },
    { value: "Study participant: Medication prescription", label: "Rezept" },
    { value: "Follow up via phone/message: Typed in PZN", label: "Nacherhebung: Tastatureingabe der PZN" },
    { value: "Follow up via phone/message: Medication name", label: "Nacherhebung: Arzneimittelname" },
];

export const administeredByDoctorOptions: { value: SchemaAdministeredByDoctorAnswers; label: string }[] = [
    { value: 'prescribed', label: 'ja, auf Rezept' },
    { value: 'recommended', label: 'vom Arzt empfohlen' },
    { value: 'no', label: 'nein' },
    { value: 'unknown', label: 'unbekannt' },
];

export const frequencyOptions: { value: SchemaIntakeRegularOrAsNeededAnswers; label: string }[] = [
    { value: "as needed", label: "nach Bedarf" },
    { value: "regular", label: "regelmäßig" },
];

export const doseIntervalOptions: { value: SchemaIntervalOfDailyDoseAnswers; label: string }[] = [
    {
        value: "Unknown",
        label: "unbekannt"
    },
    {
        value: "Daily",
        label: "täglich"
    },
    {
        value: "every 2. day",
        label: "jeden 2. Tag"
    },
    {
        value: "every 3. day",
        label: "jeden 3. Tag"
    },
    {
        value: "every 4. day / twice a week",
        label: "jeden 4. Tag = 2x pro Woche"
    },
    {
        value: "intervals of one week or more",
        label: "Im Abstand von 1 Woche und mehr"
    },
    {
        value: "intervals of one month or more",
        label: "Im Abstand von 1 Monat und mehr",
    },
    {
        value: "intervals of one year or more",
        label: "Im Abstand von 1 Jahr und mehr",
    },
];

export const medsTakenTodayOptions: { value: SchemaConsumedMedsTodayAnswers; label: string }[] = [
    {
        value: "Yes",
        label: "Ja",
    },
    {
        value: "No",
        label: "Nein",
    },
    {
        value: "UNKNOWN",
        label: "Unbekannt",
    },
];

export const startDateOptions: { value: SchemaIntakeStartDateOption; label: string }[] = [
    {
        value: "at_least_12_months",
        label: "Mindestens 12 Monate",
    },
    {
        value: "unknown",
        label: "Unbekannt",
    },
];

export const endDateOptions: { value: SchemaIntakeEndDateOption; label: string }[] = [
    {
        value: "ongoing",
        label: "Wird aktuell eingenommen",
    },
    {
        value: "unknown",
        label: "Unbekannt",
    },
];

export const datePrecisionOptions: { value: SchemaIntakeDatePrecision; label: string }[] = [
    {
        value: "day",
        label: "Exakter Tag",
    },
    {
        value: "month",
        label: "Monat und Jahr",
    },
    {
        value: "year",
        label: "Nur Jahr",
    },
];

export const monthOptions: { value: string; label: string }[] = [
    { value: "01", label: "Januar" },
    { value: "02", label: "Februar" },
    { value: "03", label: "März" },
    { value: "04", label: "April" },
    { value: "05", label: "Mai" },
    { value: "06", label: "Juni" },
    { value: "07", label: "Juli" },
    { value: "08", label: "August" },
    { value: "09", label: "September" },
    { value: "10", label: "Oktober" },
    { value: "11", label: "November" },
    { value: "12", label: "Dezember" },
];

export const probandExternalIdNormalizationOptions: { value: SchemaProbandExternalIdNormalization; label: string }[] = [
    {
        value: "none",
        label: "Keine Normalisierung",
    },
    {
        value: "lowercase",
        label: "Kleinbuchstaben erzwingen",
    },
    {
        value: "uppercase",
        label: "Großbuchstaben erzwingen",
    },
];

export const plausibilityErrorMessages: { rule: string, message: string, messageTemplate?: string }[] = [
    {
        rule: "end_date_before_start_date",
        message: "Enddatum liegt vor Startdatum"
    },
    {
        rule: "start_date_in_future",
        message: "Startdatum liegt in der Zukunft"
    },
    {
        rule: "end_date_in_future",
        message: "Enddatum liegt in der Zukunft"
    },
    {
        rule: "consumed_today_with_future_start_date",
        message: "Heute eingenommen, aber Einnahme noch nicht begonnen",
        messageTemplate: "Einnahme am Tag der Untersuchung (%s) ist nicht möglich, wenn der Einnahmezeitraum erst danach beginnt",
    },
    {
        rule: "consumed_today_with_past_end_date",
        message: "Einnahme beendet, aber heute eingenommen",
        messageTemplate: "Einnahme am Tag der Untersuchung (%s) ist nicht möglich, wenn der Einnahmezeitraum bereits zuvor endete",
    },
    {
        rule: "dose_per_day_set_while_unknown",
        message: "Tagesdosis angegeben und gleichzeitig als 'unbekannt' markiert",
    },
    {
        rule: "dose_per_day_unknown_for_as_needed_intake",
        message: "'Tagesdosis unbekannt' darf bei 'nach Bedarf' nicht gesetzt sein",
    },
    {
        rule: "dose_per_day_placeholder",
        message: "Tagesdosis 0 oder 9999 nicht erlaubt, bitte 'unbekannt' setzen",
    },
    {
        rule: "dose_per_day_negative",
        message: "Tagesdosis muss positive Zahl sein"
    },
    {
        rule: "start_date_implausibly_old",
        message: "Startdatum unrealistisch lange her",
        messageTemplate: "Das Datum darf nicht vor %s liegen"
    },
    {
        rule: "end_date_implausibly_old",
        message: "Enddatum unrealistisch lange her",
        messageTemplate: "Das Datum darf nicht vor %s liegen"
    },
];

// Issue #388
export const eventTypeModeLabels: Record<SchemaEventTypeMode, string> = {
    fixed: "Festgelegt",
    default: "Vorbelegt",
    required_choice: "Auswahl durch Interviewer",
};

export const eventTypeModeOptions: { value: SchemaEventTypeMode | ""; label: string }[] = [
    { value: "", label: "Nicht erfassen" },
    { value: "fixed", label: `${eventTypeModeLabels.fixed} – immer dieser Erhebungsmodus, nicht änderbar` },
    { value: "default", label: `${eventTypeModeLabels.default} – vorausgewählt, änderbar` },
    { value: "required_choice", label: `${eventTypeModeLabels.required_choice} – muss bei jedem Interview gewählt werden` },
];

export const grantScopeLabels: Record<SchemaGrantScope, string> = {
    study: "Diese Studie",
    all_studies: "Alle Studien",
    instance: "Gesamte Anwendung",
};

// Sources of a grant except `oidc:<provider>`, which carries the provider and is labelled
// by useGetGrantSourceLabel.
export const grantSourceLabels: Record<string, string> = {
    manual: "In DZDMedLog vergeben",
    config: "Konfiguration",
    provisioning: "Vorab eingerichtet",
    legacy: "Aus altem Rechtemodell übernommen",
    open_access: "Offene Studie",
};

// Why a grant can not be revoked here (`not_revocable_reason`); only these reasons occur there.
export const notRevocableReasonLabels: Partial<Record<SchemaDenialReason, string>> = {
    managed_by_idp: "Kommt vom Identity Provider und wird dort verwaltet.",
    managed_by_config: "Kommt aus der Konfiguration der Anwendung und wird dort verwaltet.",
    missing_capability: "Ihnen fehlt das Recht, diese Rolle zu entziehen.",
    token_scope: "Ihr API-Token reicht nicht aus, um diese Rolle zu entziehen.",
    open_access: "Gilt, solange die Studie für alle angemeldeten Benutzer offen ist.",
};

// The server checks the key and answers with a generic validation error, so the allowed
// characters are named up front.
export const studyKeyHelpText = "Technischer Bezeichner der Studie, auf den sich zum Beispiel die Zuordnung von Gruppen des Identity Providers bezieht. Er ändert sich nicht, wenn die Studie umbenannt wird. Erlaubt sind Kleinbuchstaben, Ziffern und einzelne Bindestriche.";
