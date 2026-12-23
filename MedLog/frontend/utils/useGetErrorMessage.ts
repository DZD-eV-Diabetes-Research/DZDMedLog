import {isAccessDeniedResponse, isFastAPIError, isFastAPIPlausibilityError, isFastAPIValidationError, isFetchError} from "~/type-helper";

export default function (errorObject: unknown): string {
    const error = isRef(errorObject) ? errorObject.value : errorObject;

    if (isFetchError(error) || isNuxtError(error)) {
        if (isAccessDeniedResponse(error.data)) {
            // Already German, and says what is missing and who can do it instead.
            return error.data.detail;
        } else if (isFastAPIValidationError(error.data) && error.data.detail) {
            return error.data.detail.map(item => {
                return `[${item.loc.join('/')}] ${item.msg}`;
            }).join(', ');
        } else if (isFastAPIPlausibilityError(error.data)) {
            return error.data.detail.msg;
        } else if (isFastAPIError(error.data)) {
            if (typeof error.data.detail == 'object' && 'message' in error.data.detail) {
                return String(error.data.detail.message);
            } else if (typeof error.data.detail == 'object' && 'error' in error.data.detail) {
                return String(error.data.detail.error);
            }

            return String(error.data.detail);
        }

        return error.message ?? error.statusMessage ?? "";
    }

    return String(error);
}
