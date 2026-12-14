# Create this calibrated PTQ project in the supplied output directory.
if {[llength $argv] != 1} {error "Supply the output project directory"}
set configuration [file dirname [file normalize [info script]]]
set argv [linsert $argv 0 $configuration]
source [file join $configuration .. .. .. .. scripts create_ptq_project.tcl]
