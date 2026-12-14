`timescale 1ns/1ps
module ptq_tb;
    logic clk = 0, rst_n = 0;
    bit finished = 0;
    initial while (!finished) #5 clk = ~clk;
    logic [31:0] inputs [0:1567], expected [0:19];
    logic [31:0] x;
    wire [31:0] y;
    logic valid = 0, last = 0, ready_out = 0;
    wire ready_in, valid_out, last_out;
    mlp dut (.clk(clk), .rst_n(rst_n), .s_axis_tdata(x), .s_axis_tvalid(valid),
             .s_axis_tready(ready_in), .s_axis_tlast(last), .m_axis_tdata(y),
             .m_axis_tvalid(valid_out), .m_axis_tlast(last_out), .m_axis_tready(ready_out),
             .dbg_valid_in(), .dbg_valid_out());
    initial begin
        $readmemh("inputs.mem", inputs);
        $readmemh("expected.mem", expected);
        repeat (4) @(negedge clk);
        rst_n = 1;
        for (int i=0; i<1568; i++) begin
            if (i % 17 == 0) @(negedge clk);
            x = inputs[i];
            valid = 1;
            last = i % 784 == 783;
            do @(posedge clk); while (!ready_in);
            @(negedge clk);
            valid = 0;
        end
    end
    initial begin
        for (int i=0; i<20; i++) begin
            do @(posedge clk); while (!valid_out);
            repeat (3) begin
                if (valid_out !== 1'b1 || y !== expected[i] || last_out !== (i % 10 == 9))
                    $fatal(1, "Logit %0d: got %h last=%b expected %h", i, y, last_out, expected[i]);
                @(posedge clk);
            end
            @(negedge clk);
            ready_out = 1;
            @(negedge clk);
            ready_out = 0;
        end
        finished = 1;
        $display("PASS: 20 PTQ logits");
        $finish;
    end
    initial begin
        repeat (3000000) @(posedge clk);
        $fatal(1, "PTQ stream timeout");
    end
endmodule
