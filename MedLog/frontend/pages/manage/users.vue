<script setup lang="ts">
import {
  computed,
  ref,
  onMounted,
  useToast,
  useUserStore,
} from "#imports";
import type { SchemaAccessGrantRead } from "#open-fetch-schemas/medlogapi";
import { grantScopeLabels } from "~/constants";

const studyPermissionStore = useStudyPermissionStore();
const toast = useToast();
const userStore = useUserStore();

const activationModalVisible = ref(false);
const deactivationModalVisible = ref(false);
const globalGrants = ref<SchemaAccessGrantRead[]>([]);
const userIdToActivate = ref('');
const userIdToDeactivate = ref('');
const usersPending = ref(false);

const globalRoleLabelsByUserId = computed(() => {
  const labelsByUserId: Record<string, string[]> = {};
  for (const grant of globalGrants.value) {
    // A study role on all studies is named with its scope, so it is not mistaken for an
    // instance role of the same name.
    const label = grant.scope === 'all_studies'
        ? `${grant.role_label} (${grantScopeLabels.all_studies})`
        : grant.role_label;
    labelsByUserId[grant.user_id] = [...(labelsByUserId[grant.user_id] ?? []), label];
  }
  return labelsByUserId;
});

async function activateUser(): Promise<void> {
  try {
    await userStore.setActive(userIdToActivate.value, true)
    activationModalVisible.value = false;
    userIdToActivate.value = ''
  } catch (error) {
    toast.add({
      title: "Konnte User nicht aktivieren",
      description: useGetErrorMessage(error),
    });
  }
}

async function deactivateUser(): Promise<void> {
  try {
    await userStore.setActive(userIdToDeactivate.value, false)
    deactivationModalVisible.value = false;
    userIdToDeactivate.value = ''
  } catch (error) {
    toast.add({
      title: "Konnte User nicht deaktivieren",
      description: useGetErrorMessage(error),
    });
  }
}

async function onActivateUser(userId: string) {
  userIdToActivate.value = userId;
  activationModalVisible.value = true;
}

async function onDeactivateUser(userId: string) {
  userIdToDeactivate.value = userId;
  deactivationModalVisible.value = true;
}

async function loadGlobalGrants() {
  try {
    const instanceGrants = await useGetAccessGrants('instance');
    const allStudiesGrants = await useGetAccessGrants('all_studies');
    globalGrants.value = [...instanceGrants, ...allStudiesGrants];
  } catch (error) {
    toast.add({
      title: "Konnte globale Rollen nicht laden",
      description: useGetErrorMessage(error),
    });
  }
}

onMounted(async () => {
  if (!studyPermissionStore.currentUserCanReadUsers) {
    return;
  }

  usersPending.value = true;
  try {
    await userStore.loadUsers();
  } catch (error) {
    toast.add({
      title: "Konnte Benutzer nicht laden",
      description: useGetErrorMessage(error),
    });
  }
  await loadGlobalGrants();
  usersPending.value = false;
});
</script>

<template>
  <section v-if="studyPermissionStore.currentUserCanReadUsers" class="container w-11/12 lg:w-8/12 xl:w-6/12 mx-auto mt-8">
    <h1 class="text-4xl font-normal text-center mb-4">Kontoverwaltung</h1>

    <p class="my-4 text-center text-gray-500">
      Hier können Benutzerkonten aktiviert und deaktiviert werden. Globale Rollen werden derzeit nur angezeigt.
    </p>

    <UserManagementTable
        :loading="usersPending"
        :global-role-labels-by-user-id="globalRoleLabelsByUserId"
        :users="userStore.allUsers"
        :current-user="userStore.currentUser"
        @activate-user="onActivateUser"
        @deactivate-user="onDeactivateUser"
    />
    <ConfirmationModal
        v-model="activationModalVisible"
        confirm-label="Aktivieren"
        @cancel="activationModalVisible = false"
        @confirm="activateUser"
    >
      <template #description>
        <p class="break-all">
          Möchten Sie den User
          <span class="font-semibold">{{ userStore.nameForUser(userIdToActivate) ?? 'N/A' }}</span>
          wirklich aktivieren?
        </p>
      </template>
    </ConfirmationModal>
    <ConfirmationModal
        v-model="deactivationModalVisible"
        :is-dangerous-to-confirm="true"
        confirm-label="Deaktivieren"
        @cancel="deactivationModalVisible = false"
        @confirm="deactivateUser"
    >
      <template #description>
        <p class="break-all">
          Möchten Sie den User
          <span class="font-semibold">{{ userStore.nameForUser(userIdToDeactivate) ?? 'N/A' }}</span>
          wirklich deaktivieren?
        </p>
      </template>
    </ConfirmationModal>
  </section>
  <section v-else class="container w-11/12 lg:w-8/12 xl:w-6/12 mx-auto mt-8">
    <ErrorMessage
        title="Keine Berechtigung"
        message="Ihnen fehlt die Berechtigung für diese Seite"
    />
  </section>
</template>

<style scoped>

</style>
