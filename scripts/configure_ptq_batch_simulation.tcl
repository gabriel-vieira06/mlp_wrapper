# Source in an open generated PTQ project with simulation closed.
set ptq_scripts [file dirname [file normalize [info script]]]
source [file join $ptq_scripts create_topology_project.tcl]

proc ::mlp_topology_project::configure_ptq_batch {scripts} {
    set project [current_project]
    set project_dir [get_property DIRECTORY $project]
    set manifest [file join $project_dir ptq_sources quantization.json]
    if {![file isfile $manifest]} {error "Missing PTQ project manifest: $manifest"}
    set repo [file dirname $scripts]
    set sources [simulation_sources $repo]
    set include_dir [file join $repo Vivado ptq]
    set sim_dir [file join $project_dir ptq_batch_sim]
    file mkdir $sim_dir
    set lut [file join $sim_dir ptq_pixel_codes.mem]
    set python python3
    if {[info exists ::env(PTQ_PYTHON)]} {set python $::env(PTQ_PYTHON)}
    exec $python [file join $scripts ptq_pixel_lut.py] $manifest $lut
    set sim [get_filesets sim_1]
    foreach path [concat $sources [list $lut]] {
        if {![llength [get_files -quiet -of_objects $sim $path]]} {
            add_files -fileset sim_1 -norecurse $path
        }
    }
    foreach {property value} [list verilog_define MLP_PTQ_BATCH include_dirs $include_dir] {
        set values [get_property $property $sim]
        if {$value ni $values} {set_property $property [linsert $values end $value] $sim}
    }
    set_property top mlp_variant_tb $sim
    set_property generic {BATCH_ID=0 NUM_TESTS=1000} $sim
    source [file join $scripts configure_lightweight_simulation.tcl]
    update_compile_order -fileset sim_1
}

::mlp_topology_project::configure_ptq_batch $ptq_scripts
