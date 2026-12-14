`timescale 1ns/1ps
module test_rv32i_system;
    reg clk = 0, rst = 1;
    wire booting, trap;
    wire [3:0] trap_cause;
    wire [31:0] pc, instruction, count;
    rv32i_system dut(.*);

    task tick;
        begin
            #5 clk = 1;
            #5 clk = 0;
        end
    endtask

    task boot;
        begin
            rst = 1;
            tick;
            rst = 0;
            repeat (8) begin
                if (booting !== 1) $fatal(1, "boot ended early");
                tick;
            end
            if (booting !== 0 || pc !== 0 || instruction !== 32'h10000093)
                $fatal(1, "boot failed");
        end
    endtask

    integer i;
    initial begin
        boot;
        tick;
        tick;
        for (i = 1; i <= 100; i = i + 1) begin
            repeat (6) tick;
            if (count !== i || dut.mem[65] !== i || pc !== 8 || trap !== 0)
                $fatal(1, "bad loop %d", i);
        end
        boot;
        tick;
        tick;
        if (count !== 0) $fatal(1, "counter did not restart");
        // Change RAM after boot. Execute SB and SH in the same word.
        dut.mem[2] = 32'hfff00113; // addi x2,x0,-1
        dut.mem[3] = 32'h002080a3; // sb x2,1(x1)
        dut.mem[4] = 32'h00209123; // sh x2,2(x1)
        dut.mem[5] = 32'h00100073; // ebreak
        repeat (4) tick;
        if (count !== 32'hffffff00 || trap !== 1 || trap_cause !== 3 || pc !== 20)
            $fatal(1, "masked store or trap failed");
        $display("PASS: rv32i_system");
        $finish;
    end
endmodule
