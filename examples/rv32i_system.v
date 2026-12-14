// Standalone TC architecture. Compile together with rv32i.v.
// One 64 KiB little-endian SRAM. Addresses wrap at 64 KiB.
// Game state starts at zero. For RTL simulation pulse rst for one clock.
module rv32i_system (
    input wire clk, rst,
    output wire booting,
    output wire [31:0] pc, instruction, count,
    output wire trap,
    output wire [3:0] trap_cause
);
    reg [31:0] mem [0:16383];
    reg [3:0] boot_index = 0;
    assign booting = !boot_index[3];
    always @(posedge clk) begin
        if (rst)
            boot_index <= 0;
        else if (booting)
            boot_index <= boot_index + 1'b1;
    end

    // The game starts SRAM empty. Copy one instruction per clock while
    // holding the CPU in reset. All subsequent fetches come from RAM.
    wire [31:0] boot_word =
        boot_index == 0 ? 32'h10000093 : // addi x1,x0,256
        boot_index == 1 ? 32'h0000a023 : // sw   x0,0(x1)
        boot_index == 2 ? 32'h0000a103 : // lw   x2,0(x1)
        boot_index == 3 ? 32'h00110113 : // addi x2,x2,1
        boot_index == 4 ? 32'h0020a023 : // sw   x2,0(x1)
        boot_index == 5 ? 32'h0000a183 : // lw   x3,0(x1)
        boot_index == 6 ? 32'h0030a223 : // sw   x3,4(x1)
                          32'hfedff06f;  // jal  x0,-20

    wire [31:0] addr, wdata;
    wire [3:0] wstrb;
    wire [31:0] rdata = mem[addr[15:2]];
    assign instruction = mem[pc[15:2]];
    assign count = mem[14'd64]; // 0x100

    rv32i cpu (
        .clk(clk), .rst(rst | booting),
        .imem_addr(pc), .imem_rdata(instruction),
        .dmem_addr(addr), .dmem_rdata(rdata), .dmem_read(),
        .dmem_wdata(wdata), .dmem_wstrb(wstrb),
        .trap(trap), .trap_cause(trap_cause)
    );

    wire [13:0] index = booting ? {11'b0, boot_index[2:0]} : addr[15:2];
    wire [31:0] data = booting ? boot_word : wdata;
    wire [3:0] mask = rst ? 4'b0 : booting ? 4'hf : wstrb;
    genvar lane;
    generate
        for (lane = 0; lane < 4; lane = lane + 1) begin : bytes
            always @(posedge clk)
                if (mask[lane])
                    mem[index][lane*8 +: 8] <= data[lane*8 +: 8];
        end
    endgenerate
endmodule
