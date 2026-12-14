# Create a clean Vivado 2022.2 PYNQ-Z1 project for a selected topology.
# Entry points live in Vivado/topologies/<name>/create_project.tcl:
#   vivado -mode batch -source Vivado/topologies/256/create_project.tcl \
#       -tclargs /outside/checkout/mlp_256 /path/to/256/mem
# No synthesis, implementation or bitstream run is launched.

namespace eval ::mlp_topology_project {
    variable hidden_sizes [dict create \
        64_32 {64 32} \
        500_500 {500 500} \
        256_128 {256 128} \
        256 {256} \
        512_256_128 {512 256 128}]
}

proc ::mlp_topology_project::memory_requirements {variant hidden} {
    set sizes [concat 784 $hidden 10]
    set requirements [dict create]
    for {set layer 1} {$layer < [llength $sizes]} {incr layer} {
        set inputs [lindex $sizes [expr {$layer - 1}]]
        set outputs [lindex $sizes $layer]
        dict set requirements mlp_${variant}_H${layer}W.mem [expr {$inputs * $outputs}]
        dict set requirements mlp_${variant}_H${layer}B.mem $outputs
    }
    return $requirements
}

proc ::mlp_topology_project::read_weight_format {mem_dir} {
    set marker [file join $mem_dir weight_format.txt]
    if {![file exists $marker]} {
        return Q10.22
    }
    set stream [open $marker r]
    set weight_format [string trim [read $stream]]
    close $stream
    if {$weight_format ni {Q10.22 Q4.28}} {
        error "Invalid weight format in $marker: expected Q4.28 or Q10.22."
    }
    return $weight_format
}

proc ::mlp_topology_project::stage_synthesis_memories {project_dir requirements {weight_format Q10.22}} {
    # The synthesis pre-hook runs in the run directory. Give $readmemh
    # the exact registered project copies, independent of Vivado's search path.
    if {[read_weight_format $project_dir] ne $weight_format} {
        error "Weight format changed after creating the project. Generate a new project for the new format."
    }
    puts "MLP weight format: $weight_format"
    validate_memories $project_dir $requirements
    dict for {name words} $requirements {
        set source [file join $project_dir $name]
        set target [file join [pwd] $name]
        if {$source ne $target} {
            file copy -force $source $target
        }
        puts "MLP synthesis memory: $source -> $target ($words words)"
    }
}

proc ::mlp_topology_project::validate_memories {mem_dir requirements} {
    set missing [list]
    dict for {name expected} $requirements {
        if {![file isfile [file join $mem_dir $name]]} {
            lappend missing "$name ($expected words)"
        }
    }
    if {[llength $missing]} {
        error "Missing topology memory files in $mem_dir: [join $missing {, }]. Supply the memory files for this topology."
    }
    dict for {name expected} $requirements {
        set path [file join $mem_dir $name]
        set stream [open $path r]
        set words 0
        set line_number 0
        set status [catch {
            while {[gets $stream line] >= 0} {
                incr line_number
                set word [string trim $line]
                if {$word eq ""} {continue}
                if {![regexp {^[0-9a-fA-F]{8}$} $word]} {
                    error "Invalid 32-bit word in $path at line $line_number: expected exactly eight hexadecimal digits per nonempty line."
                }
                incr words
            }
        } message options]
        close $stream
        if {$status} {return -options $options $message}
        if {$words != $expected} {
            error "Wrong memory size for $path: expected $expected 32-bit words, found $words."
        }
    }
}

proc ::mlp_topology_project::simulation_sources {repo_dir} {
    set sources [list [file join $repo_dir Vivado topologies common mlp_variant_tb.sv]]
    set batch_dir [file join $repo_dir Vivado topologies test_data mnist_batches]
    set missing [list]
    # The splitter validates record counts/content before publishing this set.
    # Projects require all matched pairs, so changing BATCH_ID needs no reimport.
    for {set batch 0} {$batch < 10} {incr batch} {
        set suffix [format %02d $batch]
        foreach kind {test_samples test_labels} {
            set name ${kind}_${suffix}.mem
            set path [file join $batch_dir $name]
            lappend sources $path
            if {![file isfile $path]} {lappend missing $name}
        }
    }
    if {[llength $missing]} {
        error "Missing MNIST batch files in $batch_dir: [join $missing {, }]. Prepare all ten matched sample/label pairs (00 through 09) before creating the project."
    }
    return $sources
}

proc ::mlp_topology_project::build_block_design {bd_script weight_format} {
    # This export supplies the complete original PS DDR/MIO and DMA wiring.
    # Its no-project fallback is deliberately avoided by creating ours first.
    source $bd_script
    set designs [get_files -quiet */mlp_design.bd]
    if {[llength $designs] != 1 || [llength [get_bd_cells -quiet mlp_0]] != 1} {
        error "Block-design creation failed: expected mlp_design.bd and module reference mlp_0."
    }
    if {$weight_format eq "Q4.28"} {
        set_property CONFIG.WEIGHT_FRACTION_BITS 28 [get_bd_cells mlp_0]
    }
    # The old PYNQ export uses 25 MHz; preserve the current project's 50 MHz.
    set_property CONFIG.PCW_FPGA0_PERIPHERAL_FREQMHZ 50 [get_bd_cells processing_system7_0]
    # Use the project sources and staged memories in the same synthesis run.
    set_property SYNTH_CHECKPOINT_MODE None $designs
    validate_bd_design
    save_bd_design
    generate_target all $designs
    set wrappers [make_wrapper -files $designs -top]
    add_files -norecurse $wrappers
    set_property top mlp_design_wrapper [get_filesets sources_1]
    update_compile_order -fileset sources_1
    update_compile_order -fileset sim_1
}

proc ::mlp_topology_project::create {variant_dir argv} {
    variable hidden_sizes
    if {[llength $argv] > 2} {
        error "Usage: create_project.tcl ?output_directory? ?memory_directory?"
    }
    set variant_dir [file normalize $variant_dir]
    set variant [file tail $variant_dir]
    if {![dict exists $hidden_sizes $variant]} {
        error "Unknown topology: $variant"
    }
    set repo_dir [file normalize [file join $variant_dir .. .. ..]]
    set project_script [file join $repo_dir scripts create_topology_project.tcl]
    set rtl_dir [file join $repo_dir Vivado updated_mlp_wrapper.srcs sources_1 new]
    set output_dir [file normalize [file join [file dirname $repo_dir] mlp_${variant}_vivado]]
    set mem_dir [file join $variant_dir mem]
    if {$variant eq "64_32"} {
        # Reuse the trained baseline memories from the original project.
        set mem_dir $rtl_dir
    }
    if {[llength $argv] >= 1} {set output_dir [file normalize [lindex $argv 0]]}
    if {[llength $argv] == 2} {set mem_dir [file normalize [lindex $argv 1]]}
    if {$output_dir eq $repo_dir || [string first "${repo_dir}/" "${output_dir}/"] == 0} {
        error "Output directory must be outside the repository: $output_dir"
    }
    if {[file exists $output_dir]} {
        if {![file isdirectory $output_dir]} {error "Output path is not a directory: $output_dir"}
        foreach entry [glob -nocomplain -tails -directory $output_dir * .*] {
            if {$entry ni {. ..}} {
                error "Refusing to overwrite nonempty output directory: $output_dir"
            }
        }
    }

    # All input checks happen before create_project or any output is written.
    set weight_format [read_weight_format $mem_dir]
    set requirements [memory_requirements $variant [dict get $hidden_sizes $variant]]
    validate_memories $mem_dir $requirements
    set sources [list]
    foreach name {ReLU.sv dense.sv hard_sigmoid.sv hard_tanh.sv leakyReLU.sv mem_behavioral_B.sv mem_behavioral_W.sv mult2c.sv step.sv} {
        lappend sources [file join $rtl_dir $name]
    }
    lappend sources [file join $repo_dir Vivado topologies common mlp_topology.sv]
    lappend sources [file join $variant_dir mlp.v]
    set simulation_sources [simulation_sources $repo_dir]
    set bd_script [file join $repo_dir PYNQ mlp.tcl]
    set simulation_profile [file join $repo_dir scripts configure_lightweight_simulation.tcl]
    set simulation_runtime [file join $repo_dir scripts xsim_run_batch.tcl]
    foreach path [concat $sources $simulation_sources [list $bd_script $simulation_profile $simulation_runtime]] {
        if {![file isfile $path]} {error "Missing project source: $path"}
    }
    if {![llength [info commands create_project]] || ![llength [info commands version]]} {
        error "Run this script inside Vivado 2022.2."
    }
    if {[string first 2022.2 [version -short]] != 0} {
        error "The block-design export requires Vivado 2022.2; current version: [version -short]."
    }
    if {[llength [get_projects -quiet]]} {
        error "Close the current Vivado project before creating this topology project."
    }

    file mkdir $output_dir
    set old_directory [pwd]
    set status [catch {
        cd $output_dir
        create_project mlp_$variant $output_dir -part xc7z020clg400-1
        set_property target_language Verilog [current_project]
        set_property simulator_language Mixed [current_project]
        add_files -norecurse $sources
        add_files -fileset sim_1 -norecurse $simulation_sources
        set_property top mlp_variant_tb [get_filesets sim_1]
        set_property generic {BATCH_ID=0 NUM_TESTS=1000} [get_filesets sim_1]
        if {$weight_format eq "Q4.28"} {
            set_property verilog_define {MLP_WEIGHT_FRACTION_BITS=28} [get_filesets sim_1]
        }
        source $simulation_profile
        dict for {name expected} $requirements {
            set staged [file join $output_dir $name]
            file copy [file join $mem_dir $name] $staged
            add_files -norecurse $staged
        }
        set marker [file join $mem_dir weight_format.txt]
        if {[file isfile $marker]} {
            file copy $marker $output_dir
        }
        set synth_hook [file join $output_dir stage_mlp_memories.tcl]
        set stream [open $synth_hook w]
        set hook_status [catch {
            puts $stream [list source $project_script]
            puts $stream [list ::mlp_topology_project::stage_synthesis_memories $output_dir $requirements $weight_format]
        } hook_message hook_options]
        close $stream
        if {$hook_status} {
            return -options $hook_options $hook_message
        }
        set_property STEPS.SYNTH_DESIGN.TCL.PRE $synth_hook [get_runs synth_1]
        update_compile_order -fileset sources_1

        build_block_design $bd_script $weight_format
        puts "Created [file join $output_dir mlp_${variant}.xpr]"
        puts "Topology: 784 -> [join [dict get $hidden_sizes $variant] { -> }] -> 10; weights and biases: $weight_format; FCLK0=50 MHz."
        puts "No synthesis or implementation was run. Device fit depends on the trained memory contents."
    } message options]
    cd $old_directory
    if {$status} {return -options $options $message}
}
