<script setup lang="ts">
import {
  computed,
  ref,
  onMounted,
  useToast,
  useUserStore,
} from "#imports";
import type { SchemaAccessGrantCreate, SchemaAccessGrantRead } from "#open-fetch-schemas/medlogapi";

const accessStore = useAccessStore();
const toast = useToast();
const userStore = useUserStore();

const activationModalVisible = ref(false);
const deactivationModalVisible = ref(false);
const globalGrants = ref<SchemaAccessGrantRead[]>([]);
const grantModalVisible = ref(false);
const grantToRevoke = ref<SchemaAccessGrantRead>();
const isSavingGrant = ref(false);
const revokeModalVisible = ref(false);
const userIdToGrantRoleTo = ref('');
const userIdToActivate = ref('');
const userIdToDeactivate = ref('');
const usersPending = ref(false);

const globalGrantsByUserId = computed(() => {
  const grantsByUserId: Record<string, SchemaAccessGrantRead[]> = {};
  for (const grant of globalGrants.value) {
    grantsByUserId[grant.user_id] = [...(grantsByUserId[grant.user_id] ?? []), grant];
  }
  return grantsByUserId;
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

async function reloadAfterChangeOf(userId: string) {
  await loadGlobalGrants();
  // Giving up an own grant changes what the current user may do.
  if (userId === userStore.currentUser?.id) {
    await accessStore.loadAccessOfCurrentUser();
  }
}

function onGrantRole(userId: string) {
  userIdToGrantRoleTo.value = userId;
  grantModalVisible.value = true;
}

async function onGrantRoleSave(grant: SchemaAccessGrantCreate) {
  isSavingGrant.value = true;
  try {
    await useCreateAccessGrant(grant);
    grantModalVisible.value = false;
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

function onRevokeGrant(grant: SchemaAccessGrantRead) {
  grantToRevoke.value = grant;
  revokeModalVisible.value = true;
}

async function onRevokeGrantConfirmation(reason: string) {
  const grant = grantToRevoke.value;
  revokeModalVisible.value = false;
  if (!grant) {
    return;
  }

  try {
    await useDeleteAccessGrant(grant.id, reason);
    await reloadAfterChangeOf(grant.user_id);
  } catch (error) {
    toast.add({
      title: "Konnte Rolle nicht entziehen",
      description: useGetErrorMessage(error),
    });
  }
}

onMounted(async () => {
  if (!accessStore.currentUserCanReadUsers) {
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
  <section v-if="accessStore.currentUserCanReadUsers" class="container w-11/12 xl:w-8/12 mx-auto mt-8">
    <h1 class="text-4xl font-normal text-center mb-4">Kontoverwaltung</h1>

    <p class="my-4 text-center text-gray-500">
      Hier können Benutzerkonten aktiviert und deaktiviert sowie globale Rollen vergeben und entzogen werden.
    </p>

    <UserManagementTable
        :loading="usersPending"
        :global-grants-by-user-id="globalGrantsByUserId"
        :can-grant-roles="accessStore.listGlobalRolesCurrentUserCanGrant.length > 0"
        :users="userStore.allUsers"
        :current-user="userStore.currentUser"
        @activate-user="onActivateUser"
        @deactivate-user="onDeactivateUser"
        @grant-role="onGrantRole"
        @revoke-grant="onRevokeGrant"
    />
    <DZDUIModal
        v-model="grantModalVisible"
        :title="`Rolle vergeben an ${userStore.nameForUser(userIdToGrantRoleTo) ?? 'N/A'}`"
        :ui="{ width: 'w-full sm:max-w-lg' }"
        @cancel="grantModalVisible = false"
    >
      <AccessManagementGrantForm
          :grantable-roles="accessStore.listGlobalRolesCurrentUserCanGrant"
          :is-emergency-grant-only="accessStore.isEmergencyGrantOnly"
          :user-id="userIdToGrantRoleTo"
          :saving="isSavingGrant"
          @save="onGrantRoleSave"
      >
        <template #actions>
          <UButton label="Abbrechen" variant="outline" color="gray" @click="grantModalVisible = false" />
        </template>
      </AccessManagementGrantForm>
    </DZDUIModal>
    <AccessManagementRevokeGrantModal
        v-model="revokeModalVisible"
        :holder-label="grantToRevoke?.user.display_name ?? grantToRevoke?.user.user_name ?? ''"
        :role-label="grantToRevoke ? useGetRoleLabelWithScope(grantToRevoke.role_label, grantToRevoke.scope) : ''"
        @cancel="revokeModalVisible = false"
        @confirm="onRevokeGrantConfirmation"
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
  <section v-else class="container w-11/12 xl:w-8/12 mx-auto mt-8">
    <ErrorMessage
        title="Keine Berechtigung"
        message="Ihnen fehlt die Berechtigung für diese Seite"
    />
  </section>
</template>

<style scoped>

</style>
