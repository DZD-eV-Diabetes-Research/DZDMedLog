import type {
    SchemaAccessDeniedResponse,
    SchemaDrugAttrFieldDefinitionContainer,
    SchemaHttpValidationError,
    SchemaMedlogserverModelDrugDataApiDrugModelFactoryAttrRefs_1,
    SchemaMedlogserverModelDrugDataApiDrugModelFactoryAttrsMulti_1,
    SchemaMultiAttrRefs,
    SchemaEventNotEmptyErrorResponse,
} from "#open-fetch-schemas/medlogapi";
import type { FetchError } from "ofetch";
import { type H3Error, isError } from "h3";

// use ElementType<ValueOf<T>> to determine the type of items from an array type T
export type ValueOf<T> = T[keyof T];
export type ElementType<T> = T extends readonly (infer U)[] ? U : never;
type ElementUnionOfArrayProps<T> = ElementType<ValueOf<T>>;

export type FieldDefinition = ElementUnionOfArrayProps<SchemaDrugAttrFieldDefinitionContainer>

interface FastAPIError {
    detail: string | { [key: string]: string; };
}

export type PlausibilityReference = 'today' | 'interview_date' | 'earliest_plausible_date'

export interface FastAPIPlausibilityError {
    detail: {
        rule: string
        fields: string[]
        msg: string
        reference: PlausibilityReference | null
        reference_date: string | null
        context?: {
            today: string
            interview_date: string
            earliest_plausible_date: string
        }
    }
}

// The 409 of `PATCH /api/study/{study_id}` when the normalization would change for a study with
// interviews. API functions on `$medlogapi` throw a `FetchError`, those on `useMedlogapi` an
// `H3Error`; both carry the status and the body.
type NormalizationChangeError = (H3Error | FetchError) & {
    data: {
        detail: {
            affected_interview_count: number
            current_normalization: string
            message: string
            requested_normalization: string
        }
    }
}

export function isMultiValueField(fieldDefinition: FieldDefinition, _fields?: object): _fields is SchemaMedlogserverModelDrugDataApiDrugModelFactoryAttrsMulti_1 {
    return fieldDefinition.is_multi_val_field === true && !fieldDefinition.is_reference_list_field;
}

export function isMultiRefField(fieldDefinition: FieldDefinition, _fields?: object): _fields is SchemaMultiAttrRefs {
    return fieldDefinition.is_multi_val_field === true && fieldDefinition.is_reference_list_field === true;
}

export function isSingleRefField(fieldDefinition: FieldDefinition, _fields?: object): _fields is SchemaMedlogserverModelDrugDataApiDrugModelFactoryAttrRefs_1 {
    return !fieldDefinition.is_multi_val_field && fieldDefinition.is_reference_list_field === true;
}

// A refusal by the access rules (403, or 409 where it depends on the state of the data). Only the
// shape is checked: the server sends nothing but the values of its `DenialReason` enum.
export function isAccessDeniedResponse(error: unknown): error is SchemaAccessDeniedResponse {
    return typeof error === "object"
        && error !== null
        && 'detail' in error && typeof error.detail === 'string'
        && 'reason' in error && typeof error.reason === 'string';
}

export function isFastAPIError(error: unknown): error is FastAPIError {
    return typeof error === "object" && error !== null && 'detail' in error && !!error.detail;
}

export function isFastAPIEventNotEmptyError(error: unknown): error is SchemaEventNotEmptyErrorResponse {
    if (!isFastAPIError(error)) {
        return false;
    }

    return typeof error.detail === 'object'
        && error.detail !== null
        && 'interview_ids' in error.detail && Array.isArray(error.detail.interview_ids) && error.detail.interview_ids.every(value => typeof value === 'string')
}

export function isFastAPIPlausibilityError(error: unknown): error is FastAPIPlausibilityError {
    if (!isFastAPIError(error)) {
        return false;
    }

    return typeof error.detail === 'object'
        && error.detail !== null
        && 'rule' in error.detail && typeof error.detail.rule === 'string'
        && 'fields' in error.detail && Array.isArray(error.detail.fields) && error.detail.fields.every(value => typeof value === 'string')
        && 'msg' in error.detail && typeof error.detail.msg === 'string';
}

export function isFastAPIValidationError(error: unknown): error is SchemaHttpValidationError {
    if (!isFastAPIError(error)) {
        return false;
    }

    return Array.isArray(error.detail) && error.detail.every(detailObject => {
        return 'loc' in detailObject && Array.isArray(detailObject.loc) &&
            'msg' in detailObject && typeof detailObject.msg === 'string' &&
            'type' in detailObject && typeof detailObject.type === 'string';
    });
}

export function isFetchError(error: unknown): error is FetchError {
    return typeof error === 'object'
        && error !== null
        && 'request' in error
        && 'response' in error
        && 'data' in error;
}

export function isNormalizationChangeError(error: unknown): error is NormalizationChangeError {
    return (isError(error) || isFetchError(error))
        && error.statusCode === 409
        && 'data' in error
        && typeof error.data === 'object'
        && error.data !== null
        && 'detail' in error.data
        && typeof error.data.detail === 'object'
        && error.data.detail !== null
        && 'affected_interview_count' in error.data.detail
        && 'current_normalization' in error.data.detail
        && 'message' in error.data.detail
        && 'requested_normalization' in error.data.detail;
}
