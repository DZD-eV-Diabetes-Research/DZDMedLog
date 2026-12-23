<script setup lang="ts">
import type { SchemaGrantScope, SchemaRoleAssignmentRead } from "#open-fetch-schemas/medlogapi";
import type { MyRoleRow } from "~/components/AccessManagement/MyRolesTable.vue";
import { grantScopeLabels } from "~/constants";

const accessStore = useAccessStore();
const studyStore = useStudyStore();
const toast = useToast();

const isLoading = ref(true);

function toRow(assignment: SchemaRoleAssignmentRead, studyId?: string): MyRoleRow {
  const role = accessStore.getRoleFromCatalog(assignment.role);
  return {
    studyName: studyId ? (studyStore.nameForStudy(studyId) ?? 'Unbekannte Studie') : undefined,
    isStudyDeactivated: studyId ? accessStore.myAccess?.studies[studyId]?.deactivated : undefined,
    roleLabel: role?.label ?? assignment.role,
    roleDescription: role?.description,
    scopeLabel: grantScopeLabels[assignment.scope as SchemaGrantScope] ?? assignment.scope,
    sourceLabel: useGetGrantSourceLabel(assignment.source),
    expiresAt: assignment.expires_at ?? undefined,
  };
}

const globalRoles = computed((): MyRoleRow[] => {
  const myAccess = accessStore.myAccess;
  if (!myAccess) {
    return [];
  }

  // An instance role also counts for every study, so the server lists it under `all_studies`
  // as well.
  const uniqueAssignments = new Map<string, SchemaRoleAssignmentRead>();
  for (const assignment of [...myAccess.instance.roles, ...myAccess.all_studies.roles]) {
    const identity = assignment.grant_id ?? `${assignment.role}|${assignment.scope}|${assignment.source}`;
    uniqueAssignments.set(identity, assignment);
  }

  return [...uniqueAssignments.values()].map(assignment => toRow(assignment));
});

// Each study also lists the roles above, which apply to it as well; only those given for the
// study itself (including an open study) are shown here.
const studyRoles = computed((): MyRoleRow[] => {
  const myAccess = accessStore.myAccess;
  if (!myAccess) {
    return [];
  }

  return Object.values(myAccess.studies)
      .flatMap(studyAccess => studyAccess.roles
          .filter(assignment => assignment.scope === 'study')
          .map(assignment => toRow(assignment, studyAccess.study_id)))
      .sort((first, second) => (first.studyName ?? '').localeCompare(second.studyName ?? ''));
});

onMounted(async () => {
  try {
    // A grant may have been given, revoked or have run out since the rights were loaded.
    await Promise.all([
      accessStore.loadAccessOfCurrentUser(),
      studyStore.loadAvailableStudies(),
    ]);
  } catch (error) {
    toast.add({
      title: "Ihre Rechte konnten nicht geladen werden",
      description: useGetErrorMessage(error),
    });
  } finally {
    isLoading.value = false;
  }
});
</script>

<template>
  <section class="container w-11/12 xl:w-8/12 mx-auto mt-8">
    <h1 class="text-4xl font-normal text-center mb-4">Meine Rechte</h1>
    <p class="text-center mb-8">
      Diese Rollen haben Sie in DZDMedLog. Fehlt Ihnen ein Recht, wenden Sie sich an die Studienleitung oder die Administration.
    </p>

    <h2 class="text-2xl mb-2">Für die ganze Anwendung</h2>
    <p class="text-sm text-gray-500 mb-2">Rollen für alle Studien gelten auch für Studien, die später angelegt werden.</p>
    <AccessManagementMyRolesTable :roles="globalRoles" :loading="isLoading" class="mb-8" />

    <h2 class="text-2xl mb-2">In einzelnen Studien</h2>
    <AccessManagementMyRolesTable :roles="studyRoles" :loading="isLoading" is-study-shown />
  </section>
</template>
