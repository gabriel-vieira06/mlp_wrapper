module mem_behavioral_B #(
    parameter int   ADDR_WIDTH = 4,
                    DATA_WIDTH = 32,
                    DEPTH      = 16,
                    p_int      = 10,
                    t2s        = 1,
    parameter string    FILENAME    = "mem_file.txt"
)(
    //clk,
    addr,
    dout
);
    
    //input logic                   clk;
    input logic  [ADDR_WIDTH-1:0] addr;
    output logic [DATA_WIDTH-1:0] dout [t2s];
    
    logic [DATA_WIDTH-1:0] mem [DEPTH];
    
    initial begin
        // synthesis translate_off
        integer memory_file;
        memory_file = $fopen(FILENAME, "r");
        if (memory_file == 0)
            $fatal(1, "Missing bias memory: %s", FILENAME);
        $fclose(memory_file);
        // synthesis translate_on
        $readmemh(FILENAME, mem);
    end
    
    always_comb begin
    //always_ff @(posedge clk) begin
        for (int i = 0; i < t2s; i++)
            dout[i] = mem[addr];
    end
    
endmodule
