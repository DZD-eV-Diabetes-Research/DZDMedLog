<script setup lang="ts">
// Issue #409: an interview answered "Yes, meds taken" should not be completed or left without intakes
interface Props {
  // "end": the interviewer clicked "Interview abschließen", "leave": the interviewer navigates away
  reason: "end" | "leave";
  endAsNoCallback: () => Promise<void>;
}

const props = defineProps<Props>();

const modelValue = defineModel<boolean>();

const emit = defineEmits<{
  continueEditing: [];
  leave: [];
}>();

const busy = ref(false);
const endError = ref();

async function endAsNo() {
  busy.value = true;
  endError.value = undefined;
  try {
    await props.endAsNoCallback();
  } catch (error) {
    endError.value = error;
  } finally {
    busy.value = false;
  }
}
</script>

<template>
  <DZDUIModal
      v-model="modelValue"
      title="Keine Medikamente erfasst"
      :error="endError"
      :ui="{ width: 'w-full sm:max-w-lg lg:max-w-2xl' }"
      @cancel="emit('continueEditing')"
  >
    <p>
      Die Eingangsfrage wurde mit „Ja“ beantwortet, aber in diesem Interview ist noch kein Medikament erfasst.
      <template v-if="reason === 'leave'">Das Interview ist noch nicht abgeschlossen.</template>
    </p>
    <p class="mt-2">
      Wurden keine Medikamente eingenommen, schließen Sie das Interview mit der Antwort „Nein“ ab.
      Andernfalls erfassen Sie bitte zuerst die eingenommenen Medikamente.
    </p>

    <div class="grid grid-cols-3 gap-2 mt-4">
      <div class="flex flex-col gap-1 items-center text-center">
        <UButton
            label="Weiter bearbeiten"
            color="gray"
            :disabled="busy"
            @click="emit('continueEditing')"
        />
        <small>Im Interview bleiben</small>
      </div>
      <div class="flex flex-col gap-1 items-center text-center">
        <UButton
            v-if="reason === 'leave'"
            label="Trotzdem verlassen"
            title="Das Interview bleibt offen und kann später fortgesetzt werden"
            color="amber"
            :disabled="busy"
            @click="emit('leave')"
        />
        <small>Interview offen lassen</small>
      </div>
      <div class="flex flex-col gap-1 items-center text-center">
        <UButton
            label="Mit „Nein“ abschließen"
            color="red"
            :loading="busy"
            @click="endAsNo"
        />
        <small>Antwort auf die Eingangsfrage ändern und abschließen</small>
      </div>
    </div>
  </DZDUIModal>
</template>

<style scoped>

</style>
