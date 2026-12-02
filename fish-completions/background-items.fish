complete -c background-items -f
complete -c background-items -s a -l all -d 'Include disabled items'
complete -c background-items -s r -l running -d 'Only items currently running'
complete -c background-items -s v -l verbose -d 'Show label, team ID, last use'
complete -c background-items -s c -l cached -d 'Reuse last BTM dump (no auth prompt)'
complete -c background-items -l json -d 'Print JSON'
complete -c background-items -s h -l help -d 'Show help'
