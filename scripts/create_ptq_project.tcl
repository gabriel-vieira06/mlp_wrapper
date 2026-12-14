# vivado -mode batch -source scripts/create_ptq_project.tcl -tclargs CONFIG_DIR OUTPUT_DIR
set ptq_script_dir [file dirname [file normalize [info script]]]
source [file join $ptq_script_dir create_topology_project.tcl]

proc create_ptq_project {configuration output script_dir} {
    set configuration [file normalize $configuration]
    set output [file normalize $output]
    if {![string match 2022.2* [version -short]] || [llength [get_projects -quiet]]} {
        error "Use Vivado 2022.2 with no open project."
    }
    if {[file exists $output]} {
        if {![file isdirectory $output]} {error "Output is not a directory: $output"}
        foreach entry [glob -nocomplain -directory $output -tails * .*] {
            if {$entry ni {. ..}} {error "Choose an empty or new project directory: $output"}
        }
    }
    set sources [file join $output ptq_sources]
    set python python3
    if {[info exists ::env(PTQ_PYTHON)]} {set python $::env(PTQ_PYTHON)}
    exec $python [file join $script_dir prepare_ptq_sources.py] $configuration $sources
    create_project mlp_ptq $output -part xc7z020clg400-1
    set_property target_language Verilog [current_project]
    set_property simulator_language Mixed [current_project]
    add_files -norecurse [list [file join $sources mlp.v] [file join $sources ptq_dense.sv]]
    set memories [list]
    foreach path [glob -directory $sources *.mem] {
        if {[file tail $path] ni {inputs.mem expected.mem}} {lappend memories $path}
    }
    add_files -norecurse $memories
    if {[file isfile [file join $sources expected.mem]]} {
        foreach name {ptq_tb.sv inputs.mem expected.mem} {
            add_files -fileset sim_1 -norecurse [file join $sources $name]
        }
    }
    source [file join $script_dir configure_ptq_batch_simulation.tcl]
    set hook [file join $output stage_ptq_memories.tcl]
    set stream [open $hook w]
    foreach path $memories {
        puts $stream [list file copy -force $path .]
    }
    close $stream
    set_property STEPS.SYNTH_DESIGN.TCL.PRE $hook [get_runs synth_1]
    update_compile_order -fileset sources_1
    ::mlp_topology_project::build_block_design [file join $script_dir .. PYNQ mlp.tcl] PTQ
    puts "Created [file join $output mlp_ptq.xpr] from $configuration"
}

if {[llength $argv] != 2} {
    error "Usage: create_ptq_project.tcl -tclargs configuration_directory output_directory"
}
create_ptq_project {*}$argv $ptq_script_dir
