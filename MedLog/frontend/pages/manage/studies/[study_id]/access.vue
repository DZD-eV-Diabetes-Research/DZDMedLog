<script setup lang="ts">
import {
  computed,
  onMounted,
  ref,
  useRoute,
  useStudyStore,
  useToast,
} from "#imports";
import type { SchemaAccessGrantCreate, SchemaStudyAccessEntryRead } from "#open-fetch-schemas/medlogapi";
import type { UserOption } from "~/components/AccessManagement/GrantForm.vue";

const route = useRoute();
const accessStore = useAccessStore();
const studyStore = useStudyStore();
const toast = useToast();
const userStore = useUserStore();

const studyId = computed(() => route.params.study_id as string);
const currentStudy = computed(() => studyStore.getStudy(studyId.value));
const grantableRoles = computed(() => accessStore.listStudyRolesCurrentUserCanGrant(studyId.value));

const loading = ref(true);
const accessEntries = ref<SchemaStudyAccessEntryRead[]>([]);
// Changing the key builds a fresh, empty form after a successful grant.
const grantFormKey = ref(0);
const isSavingGrant = ref(false);
const entryToRevoke = ref<SchemaStudyAccessEntryRead>();
const showRevokeModal = ref(false);

async function loadAccessEntries() {
  loading.value = true;
  try {
    accessEntries.value = await useGetStudyAccessList(studyId.value);
  } catch (error) {
    toast.add({
      title: "Konnte Zugriffsrechte nicht laden",
      description: useGetErrorMessage(error),
    });
  } finally {
    loading.value = false;
  }
}

async function reloadAfterChangeOf(userId?: string) {
  await loadAccessEntries();
  // Giving up an own grant changes what the current user may do on this page.
  if (userId && userId === userStore.currentUser?.id) {
    await accessStore.loadAccessOfCurrentUser();
  }
}

async function searchUsers(searchText: string): Promise<UserOption[]> {
  try {
    const entries = await useGetUserDirectory(searchText);
    return entries
        // Deactivated accounts can not receive rights, and nobody grants rights to themselves.
        .filter(entry => !entry.deactivated && entry.id !== userStore.currentUser?.id)
        .map(entry => ({
          id: entry.id,
          label: entry.display_name ? `${entry.display_name} (${entry.user_name})` : entry.user_name,
        }));
  } catch (error) {
    toast.add({
      title: "Konnte Benutzer nicht suchen",
      description: useGetErrorMessage(error),
    });
    return [];
  }
}

async function onGrant(grant: SchemaAccessGrantCreate) {
  isSavingGrant.value = true;
  try {
    await useCreateAccessGrant(grant);
    grantFormKey.value++;
    await reloadAfterChangeOf(grant.user_id);
  } catch (error) {
    toast.add({
      title: "Konnte Rolle nicht vergeben",
      description: useGetErrorMessage(error),
    });
  } finally {
    isSavingGrant.value = false;
  }
}

function onRevoke(entry: SchemaStudyAccessEntryRead) {
  entryToRevoke.value = entry;
  showRevokeModal.value = true;
}

async function onRevokeConfirmation(reason: string) {
  const entry = entryToRevoke.value;
  showRevokeModal.value = false;
  if (!entry?.grant_id) {
    return;
  }

  try {
    await useDeleteAccessGrant(entry.grant_id, reason);
    await reloadAfterChangeOf(entry.user?.id);
  } catch (error) {
    toast.add({
      title: "Konnte Rolle nicht entziehen",
      description: useGetErrorMessage(error),
    });
  }
}

onMounted(async () => {
  await loadAccessEntries();
});
</script>

<template>
  <section v-if="accessStore.currentUserCanManageUsers(studyId)" class="container w-11/12 xl:w-8/12 mx-auto mt-8">
    <div class="flex justify-center break-all mb-4 relative items-center">
      <div class="absolute left-0">
        <UButton
            to="/manage/studies"
            label="Zurück"
            title="Zur Studienverwaltung"
            variant="outline"
            color="gray"
            icon="i-heroicons-arrow-left-circle"
        />
      </div>
      <h1 class="text-4xl font-normal text-center w-8/12">
        Zugriffsrechte für {{ studyStore.nameForStudy(studyId) }}
      </h1>
    </div>

    <WarningMessage
        v-if="currentStudy?.no_permissions"
        title="Offene Studie"
        message="Alle angemeldeten Benutzer haben Zugriff auf diese Studie, auch wenn sie hier nicht einzeln aufgeführt sind."
        class="mb-4"
    />
    <WarningMessage
        v-if="accessStore.isEmergencyGrantOnly"
        title="Externe Rechteverwaltung aktiv"
        message="Zugriffsrechte werden über Gruppen des Identity Providers vergeben. Hier kann nur die Administration befristete Notfallzugänge vergeben."
        class="mb-4"
    />
    <WarningMessage
        v-else-if="currentStudy?.is_oidc_permission_managed"
        title="Teilweise externe Rechteverwaltung"
        message="Ein Teil der Zugriffsrechte dieser Studie kommt aus Gruppen des Identity Providers und kann hier nicht entzogen werden."
        class="mb-4"
    />

    <AccessManagementTable :entries="accessEntries" :loading="loading" @revoke="onRevoke" />

    <template v-if="grantableRoles.length > 0">
      <hr class="m-8">

      <div class="flex flex-row items-center justify-center text-xl font-normal mb-4">
        <UIcon name="i-heroicons-user-plus-solid" class="mr-2" />
        <h2>Rolle vergeben</h2>
      </div>
      <div class="w-full md:w-8/12 mx-auto">
        <AccessManagementGrantForm
            :key="grantFormKey"
            :grantable-roles="grantableRoles"
            :is-emergency-grant-only="accessStore.isEmergencyGrantOnly"
            :study-id="studyId"
            :search-users="searchUsers"
            :saving="isSavingGrant"
            @save="onGrant"
        />
      </div>
    </template>

    <AccessManagementRevokeGrantModal
        v-model="showRevokeModal"
        :holder-label="entryToRevoke?.holder_label ?? ''"
        :role-label="entryToRevoke ? useGetRoleLabelWithScope(entryToRevoke.role_label, entryToRevoke.scope) : ''"
        @cancel="showRevokeModal = false"
        @confirm="onRevokeConfirmation"
    />
  </section>
  <section v-else class="container w-11/12 xl:w-8/12 mx-auto mt-8">
    <ErrorMessage
        title="Keine Berechtigung"
        message="Ihnen fehlt die Berechtigung für diese Seite"
    />
  </section>
</template>
