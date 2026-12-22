import { grantScopeLabels } from "~/constants";

// A study role on all studies is named with its scope, so it is not mistaken for the same role
// on one study. Instance roles and roles on one study need no addition where they are listed.
export default function (roleLabel: string, scope: string): string {
    if (scope === 'all_studies') {
        return `${roleLabel} (${grantScopeLabels.all_studies})`;
    }

    return roleLabel;
}
