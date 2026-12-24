{{- define "ib.labels" -}}
app.kubernetes.io/part-of: incident-board
app.kubernetes.io/managed-by: {{ .Release.Service }}
helm.sh/chart: {{ .Chart.Name }}-{{ .Chart.Version }}
{{- end }}
