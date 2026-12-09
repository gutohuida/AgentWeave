export type Grant = 'can_accept_evidence' | 'can_read_checkpoints' | 'can_recall'

export const GRANTS: { grant: Grant; label: string; title: string }[] = [
  { grant: 'can_accept_evidence', label: 'evidence', title: 'May accept or reject evidence; approval merges nothing until evidence is accepted' },
  { grant: 'can_read_checkpoints', label: 'checkpoints', title: "May read other profiles' checkpoints" },
  { grant: 'can_recall', label: 'recall', title: 'May read the recorded output behind those checkpoints' },
]
