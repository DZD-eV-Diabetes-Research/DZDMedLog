<script setup lang="ts">
const emit = defineEmits<{
  edit: [];
  delete: [];
}>();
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
      :items="[[
        {
          label: 'Interview löschen',
          slot: 'delete-interview',
          click: () => emit('delete'),
        },
      ]]"
      :popper="{ placement: 'bottom-end' }"
      :ui="{ item: { base: 'flex-col' } }"
    >
      <UButton icon="i-heroicons-chevron-down-20-solid" color="gray" variant="outline" />

      <template #delete-interview>
        <span class="font-semibold text-left self-start text-red-600">Interview löschen</span>
        <small class="text-left">
          z. B. nach falsch eingegebener Probanden-ID. Das Interview wird mit allen erfassten Medikamenten entfernt.
        </small>
      </template>
    </UDropdown>
  </UButtonGroup>
</template>

<style scoped>

</style>
