<script setup lang="ts">
// Who can delete an interview (issue #409):
// - "admin": everyone with `data.manage` on the study (study admins, admins), at any time, together with its intakes
// - "allowed": interviewers until selfDeleteUntil. Only the creator succeeds and only while there are no intakes:
//   the confirmation modal tells about intakes, the server refuses other interviewers and names the creator
// - "expired": interviewers after selfDeleteUntil
export type DeleteInterviewState = "admin" | "allowed" | "expired";

interface Props {
  deleteState: DeleteInterviewState;
  // Naive UTC, like the other datetimes of the API
  selfDeleteUntil?: string | null;
}

const props = withDefaults(defineProps<Props>(), {
  selfDeleteUntil: null,
});

const emit = defineEmits<{
  edit: [];
  delete: [];
}>();

const deleteDisabled = computed(() => props.deleteState === "expired");

const dropdownItems = computed(() => [[
  {
    label: "Interview löschen",
    slot: "delete-interview",
    disabled: deleteDisabled.value,
    click: () => emit("delete"),
  },
]]);
</script>

<template>
  <UButtonGroup orientation="horizontal">
    <UButton
      label="Interview bearbeiten"
      icon="i-heroicons-pencil"
      color="gray"
      variant="outline"
      @click="emit('edit')"
    />
    <UDropdown
      :items="dropdownItems"
      :popper="{ placement: 'bottom-end' }"
      :ui="{ item: { base: 'flex-col' } }"
    >
      <UButton icon="i-heroicons-chevron-down-20-solid" color="gray" variant="outline" />

      <template #delete-interview>
        <span
          class="font-semibold text-left self-start"
          :class="{ 'text-red-600': !deleteDisabled }"
        >
          Interview löschen
        </span>
        <small v-if="deleteState === 'admin'" class="text-left">
          z. B. nach falsch eingegebener Probanden-ID.
        </small>
        <small v-else-if="deleteState === 'allowed'" class="text-left">
          z. B. nach falsch eingegebener Probanden-ID.
          <template v-if="selfDeleteUntil">
            Möglich bis <DateTime :datetime="selfDeleteUntil" />.
          </template>
        </small>
        <small v-else class="text-left">
          <template v-if="selfDeleteUntil">
            Nur bis <DateTime :datetime="selfDeleteUntil" /> möglich.
          </template>
          Bitte wenden Sie sich an die Studien-Administration.
        </small>
      </template>
    </UDropdown>
  </UButtonGroup>
</template>

<style scoped>

</style>
