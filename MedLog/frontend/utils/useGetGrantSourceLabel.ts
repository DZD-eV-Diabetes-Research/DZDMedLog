import { grantSourceLabels } from "~/constants";

const oidcSourcePrefix = "oidc:";

export default function (source: string): string {
    if (source.startsWith(oidcSourcePrefix)) {
        return `Identity Provider (${source.slice(oidcSourcePrefix.length)})`;
    }

    return grantSourceLabels[source] ?? source;
}
