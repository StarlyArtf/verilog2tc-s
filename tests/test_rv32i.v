`timescale 1ns/1ps
`ifndef RV32I_DUT
`define RV32I_DUT rv32i
`endif
module test_rv32i;
    reg clk = 0;
    always #5 clk = ~clk;

    reg rst = 1;
    wire [31:0] pc, addr, wdata;
    wire [3:0] wstrb, cause;
    wire read_en, trap;
    reg [31:0] rom [0:31];
    reg [31:0] ram [0:15];
    wire [31:0] instr = rom[pc[6:2]];
    wire [31:0] rdata = ram[addr[5:2]];
    integer lane;

    `RV32I_DUT dut (
        .clk(clk), .rst(rst), .imem_addr(pc), .imem_rdata(instr),
        .dmem_addr(addr), .dmem_rdata(rdata), .dmem_wdata(wdata),
        .dmem_wstrb(wstrb), .dmem_read(read_en), .trap(trap), .trap_cause(cause)
    );

    always @(posedge clk)
        for (lane = 0; lane < 4; lane = lane + 1)
            if (wstrb[lane])
                ram[addr[5:2]][lane*8 +: 8] <= wdata[lane*8 +: 8];

    task reset;
        begin
            rst = 1;
            @(negedge clk);
            rst = 0;
        end
    endtask

    task expect_trap;
        input [31:0] expected_pc;
        input [3:0] expected_cause;
        begin
            wait (trap === 1'b1);
            @(negedge clk);
            if (pc !== expected_pc || cause !== expected_cause || wstrb !== 0 || read_en !== 0)
                $fatal(1, "trap pc=%h cause=%h wstrb=%h read=%b", pc, cause, wstrb, read_en);
        end
    endtask

    task expect_alu;
        input [31:0] instruction;
        input [31:0] expected;
        begin
            rom[0] = 32'hff000093; // addi x1,x0,-16
            rom[1] = 32'h00300f93; // addi x31,x0,3
            rom[2] = instruction;  // write result to x3
            rom[3] = 32'h00302023; // sw x3,0(x0)
            rom[4] = 32'h00100073; // ebreak
            ram[0] = ~expected;
            reset();
            expect_trap(16, 3);
            if (ram[0] !== expected)
                $fatal(1, "instruction %h: expected %h, got %h", instruction, expected, ram[0]);
        end
    endtask

    initial begin
        ram[0] = 0;
        ram[1] = 0;
        ram[2] = 0;
        ram[3] = 0;
        rom[0] = 32'hfff00093;  // addi x1,x0,-1
        rom[1] = 32'h00300113;  // addi x2,x0,3
        rom[2] = 32'h002081b3;  // add  x3,x1,x2 (2)
        rom[3] = 32'h00000293;  // addi x5,x0,0
        rom[4] = 32'h00128293;  // addi x5,x5,1
        rom[5] = 32'hfe229ee3;  // bne  x5,x2,-4
        rom[6] = 32'h00518033;  // add  x0,x3,x5 (discard)
        rom[7] = 32'h00001637;  // lui  x12,0x1
        rom[8] = 32'h0ff0000f;  // fence iorw,iorw
        rom[9] = 32'h001000a3;  // sb   x1,1(x0)
        rom[10] = 32'h00104203; // lbu  x4,1(x0)
        rom[11] = 32'h00100303; // lb   x6,1(x0)
        rom[12] = 32'h00402223; // sw   x4,4(x0)
        rom[13] = 32'h00602423; // sw   x6,8(x0)
        rom[14] = 32'h008003ef; // jal  x7,+8
        rom[15] = 32'h00000000; // illegal (skipped)
        rom[16] = 32'h00138413; // addi x8,x7,1
        rom[17] = 32'h00c404e7; // jalr x9,12(x8), clear bit 0 (pc=72)
        rom[18] = 32'h00902623; // sw   x9,12(x0)
        rom[19] = 32'h00100073; // ebreak

        reset();
        expect_trap(76, 3);
        if (ram[0] !== 32'h0000ff00 || ram[1] !== 255 ||
            ram[2] !== 32'hffffffff || ram[3] !== 72)
            $fatal(1, "incorrect memory signature: %h %h %h %h", ram[0], ram[1], ram[2], ram[3]);

        rom[0] = 32'h000021a3;  // sw x0,3(x0)
        reset();
        expect_trap(0, 6);
        rom[0] = 32'h00102103;  // lw x2,1(x0)
        reset();
        expect_trap(0, 4);
        rom[0] = 32'h0020006f;  // jal x0,+2
        reset();
        expect_trap(0, 0);
        rom[0] = 32'h02000033;  // mul x0,x0,x0 (outside RV32I)
        reset();
        expect_trap(0, 2);
        rom[0] = 32'h00000073;  // ecall
        reset();
        expect_trap(0, 8);

        // Register ALU operations use x1=-16 and x31=3.
        expect_alu(32'h01f081b3, 32'hfffffff3); // ADD
        expect_alu(32'h41f081b3, 32'hffffffed); // SUB
        expect_alu(32'h01f091b3, 32'hffffff80); // SLL
        expect_alu(32'h01f0a1b3, 32'h00000001); // SLT
        expect_alu(32'h01f0b1b3, 32'h00000000); // SLTU
        expect_alu(32'h01f0c1b3, 32'hfffffff3); // XOR
        expect_alu(32'h01f0d1b3, 32'h1ffffffe); // SRL
        expect_alu(32'h41f0d1b3, 32'hfffffffe); // SRA
        expect_alu(32'h01f0e1b3, 32'hfffffff3); // OR
        expect_alu(32'h01f0f1b3, 32'h00000000); // AND

        expect_alu(32'h00308193, 32'hfffffff3); // ADDI
        expect_alu(32'h00309193, 32'hffffff80); // SLLI
        expect_alu(32'h0030a193, 32'h00000001); // SLTI
        expect_alu(32'hfff0b193, 32'h00000001); // SLTIU (sign-extended -1)
        expect_alu(32'h0030c193, 32'hfffffff3); // XORI
        expect_alu(32'h0030d193, 32'h1ffffffe); // SRLI
        expect_alu(32'h4030d193, 32'hfffffffe); // SRAI
        expect_alu(32'h0030e193, 32'hfffffff3); // ORI
        expect_alu(32'h0030f193, 32'h00000000); // ANDI
        expect_alu(32'h123451b7, 32'h12345000); // LUI
        expect_alu(32'h00001197, 32'h00001008); // AUIPC at PC=8

        $display("PASS: RV32I instruction execution and precise traps");
        $finish;
    end

    initial begin
        #5000;
        $fatal(1, "timeout: pc=%h trap=%b", pc, trap);
    end
endmodule
